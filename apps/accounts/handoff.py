# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


"""Short-lived browser confirmation of an already matched bearer link."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from django.core import signing
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

MAX_AGE = 600
MAX_OPEN = 4
INVALID = UUID(int=0)


@dataclass(frozen=True)
class Confirmation:
    purpose: str
    reference: str
    department: str
    deadline: float

    def valid(self, purpose: str) -> bool:
        return self.purpose == purpose and timezone.now().timestamp() < self.deadline


@dataclass(frozen=True)
class Handoff:
    purpose: str
    path: str
    view: str

    @property
    def prefix(self) -> str:
        return f"__Secure-fd-{self.purpose}-"

    def _signer(self, request: HttpRequest, flow: UUID) -> signing.TimestampSigner:
        salt = f"firedash.confirm.{self.purpose}.{flow}.{request.scheme}://{request.get_host()}"
        # A distinct separator lets the log filter recognize even a standalone value.
        return signing.TimestampSigner(salt=salt, sep=":fdc:")

    def _redirect(self, flow: UUID, department: UUID | None) -> HttpResponse:
        args = (department, flow) if self is PRIVACY else (flow,)
        # Empty redirects need no HTML processing or ambient administrator session.
        response = HttpResponseRedirect(reverse(self.view, args=args), content_type="text/plain")
        response.status_code = 303
        return response

    def invalid(self, department: UUID | None = None) -> HttpResponse:
        return self._redirect(INVALID, department)

    @sensitive_variables()
    def start(
        self,
        request: HttpRequest,
        reference: UUID | int,
        expiry: datetime,
        department: UUID | None = None,
    ) -> HttpResponse:
        now = timezone.now().timestamp()
        deadline = min(now + MAX_AGE, expiry.timestamp())
        if deadline <= now:
            return self.invalid(department)
        flow = uuid4()
        response = self._redirect(flow, department)
        # Unique names also isolate simultaneous requests made with the same cookie jar.
        previous = [
            name
            for name, value in request.COOKIES.items()
            if value
            and name.startswith(self.prefix)
            and len(name) == len(self.prefix) + 32
            and all(c in "0123456789abcdef" for c in name[-32:])
        ]
        if len(previous) >= MAX_OPEN:
            # Cookie header order is not reliable. Discard invalid contexts first,
            # then the ones with the least remaining time.
            def deadline_for(name: str) -> float:
                old = self._load(request, UUID(hex=name[-32:]))
                return old.deadline if old else 0

            previous.sort(key=deadline_for)
            for name in previous[: len(previous) - MAX_OPEN + 1]:
                response.delete_cookie(name, path=self.path, samesite="Lax")
        value = self._signer(request, flow).sign_object(
            [str(reference), str(department or ""), deadline]
        )
        response.set_cookie(
            self.prefix + flow.hex,
            value,
            max_age=int(deadline - now),
            path=self.path,
            secure=True,
            httponly=True,
            samesite="Lax",
        )
        return response

    @sensitive_variables()
    def read(
        self, request: HttpRequest, flow: UUID, department: UUID | None = None
    ) -> Confirmation | None:
        context = self._load(request, flow)
        if context and self is PRIVACY and context.department != str(department):
            return None
        return context

    @sensitive_variables()
    def _load(self, request: HttpRequest, flow: UUID) -> Confirmation | None:
        name = self.prefix + flow.hex
        value = request.COOKIES.get(name)
        if (
            not value
            or sum(
                part.partition("=")[0].strip() == name
                for part in request.META.get("HTTP_COOKIE", "").split(";")
            )
            != 1
        ):
            return None
        try:
            reference, scope, deadline = self._signer(request, flow).unsign_object(
                value, max_age=MAX_AGE
            )
        except signing.BadSignature:
            return None
        context = Confirmation(self.purpose, reference, scope, deadline)
        return context if context.valid(self.purpose) else None

    def finish(self, response: HttpResponse, flow: UUID) -> HttpResponse:
        response.delete_cookie(self.prefix + flow.hex, path=self.path, samesite="Lax")
        return response


SETUP = Handoff("setup", "/accounts/setup/", "accounts-setup-confirm")
PRIVACY = Handoff("privacy", "/privacy/", "privacy-confirm")
REPORT = Handoff("report", "/reports/access/", "report-portal-confirm")


def malformed_link(request: HttpRequest) -> HttpResponse:
    # Avoid CommonMiddleware reflecting a bearer in Location or a technical 404.
    return HttpResponse(status=404)
