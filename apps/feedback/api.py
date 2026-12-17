# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response

from apps.report_transfer.api import ReportAPIView
from apps.report_transfer.contract import TransferError

from . import services as s


class ReceiptSerializer(serializers.Serializer[dict[str, object]]):
    status = serializers.ChoiceField(choices=["accepted"])
    ticket_id = serializers.UUIDField(required=False)


class FeedbackAPIView(ReportAPIView):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class Submission(FeedbackAPIView):
    @extend_schema(
        request={
            "application/json": {
                "type": "object",
                "additionalProperties": False,
                "required": ["protected", "encrypted_key", "iv", "ciphertext", "tag"],
                "properties": {
                    k: {"type": "string"}
                    for k in ("protected", "encrypted_key", "iv", "ciphertext", "tag")
                },
            }
        },
        responses={
            201: ReceiptSerializer,
            200: ReceiptSerializer,
            400: dict,
            403: dict,
            409: dict,
            413: dict,
            415: dict,
            429: dict,
            503: dict,
        },
    )
    def post(self, request):
        if not request.content_type or request.content_type.split(";")[0] != "application/json":
            raise TransferError("invalid_media_type", 415)
        raw = request.read(s.LIMIT + 1)
        if len(raw) > s.LIMIT:
            raise TransferError("package_too_large", 413)
        result, status = s.submit(self.installation, raw)
        return Response(result, status=status)


class Status(FeedbackAPIView):
    @extend_schema(responses={200: ReceiptSerializer, 403: dict, 404: dict})
    def get(self, request, submission_id):
        installation, vehicle = s.authorize(self.installation)
        return Response(
            s.acknowledgement(s.lookup(installation, vehicle, submission_id)),
        )
