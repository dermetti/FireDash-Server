# FireDash · FEEDBACK-01 – Abteilungsinternes Feedback und Tickets

**PRD v1.1 · 17.12.2026 · Entscheidungsvorlage zur Umsetzung**  
Server 61ab799 · iPad 5165711 · Ziel für den ersten Entwicklungstag: durchgängiger Alpha-Ablauf mit synthetischen Testdaten.

## 1. Zweck und Umfang

Anwender melden vom Einsatztablet falsche, veraltete oder fehlende Informationen an die eigene Abteilung, etwa eine falsche Wachennummer oder einen veralteten Plan. Abteilungsadministratoren übernehmen, bearbeiten und löschen diese Meldungen. Die Station beschreibt die Herkunft. Eine Zuweisung schränkt die Sichtbarkeit innerhalb der berechtigten Gruppe nicht ein.

Ausgeschlossen sind Produktsupport, Notfallmeldungen, Diagnoseprotokolle, Chat, Prioritäten, SLA, externe Ticketsysteme, zusätzliche Konten und Rückmeldungen über den Bearbeitungsstand an das Tablet. Einsatzberichtsportal, Mitgliederportal und ihre Freigaberegeln bleiben unverändert.

## 2. Datenschutz und Produktentscheidungen

Die folgenden Fristen sind Produktvorschläge für diesen Zweck. Vor Echtbetrieb dokumentiert die verantwortliche Organisation Zweck, Rechtsgrundlage, Erforderlichkeit der Fristen, Datenschutzhinweise, Kontakt für Betroffenenrechte und den Umgang mit rechtlichen Aufbewahrungspflichten. Voreinstellungen folgen Datenminimierung, Speicherbegrenzung und Datenschutz durch Technikgestaltung (DSGVO Art. 5, 17 und 25). Es gibt keine pauschale gesetzliche 30-Tage-Frist.

- Keine persönliche Anmeldung des Meldenden, Namensabfrage, Signatur oder Commander-PIN. Installation, Station und Zeitpunkt können eine Zuordnung ermöglichen. Die Meldung wird daher nicht als anonym bezeichnet.
- Vor der Eingabe sichtbar: „Nur Fehler in den Daten deiner Abteilung melden. Keine Einsatz-, Patienten- oder vertraulichen Personendaten eintragen. Prüfe Screenshots vor dem Senden. Die Abteilungsadministratoren sehen die Herkunftsstation. Die Installation wird technisch zugeordnet.“
- Vor dem Versand Zweck, Empfänger, geltende Löschfrist und Zugang zum Datenschutzhinweis anzeigen. Bilder sind freiwillig. Vorschau und Entfernen vor Versand ermöglichen. Keine automatische Übermittlung von Geräteinformationen, Standort oder Protokollen.
- Bei versehentlich übermittelten sensiblen Daten kann ein berechtigter Administrator das gesamte Ticket sofort löschen. Korrekturen erfolgen gegebenenfalls durch eine neue, bereinigte Meldung. Die Ticketreferenz dient der Zuordnung bei Löschanfragen, sie verleiht keine Zugriffsrechte.

## 3. Tablet und Dokument

Bestehenden Einstieg FeedbackView verwenden. Der bisherige Mailentwurf mit Kategorie und Bewertung entfällt. Alte feedback_draft_* Werte beim Umstieg einmalig entfernen, ohne Übermittlung. Keine dauerhaften Klartextentwürfe. Abbrechen verwirft den Entwurf nach Bestätigung.

| Feld | Vorgabe |
|---|---|
| Betreff | 1–150 Zeichen nach Trimmen, ReportDocument.title |
| Beschreibung | 1–5.000 Zeichen nach Trimmen, genau ein Textblock |
| Bilder | 0–3 JPEG, maximal 2 MiB je Bild, bestehendes Pixellimit, optionale Galerie |
| Abschlussvermerk | Optional, maximal 2.000 Zeichen, nur im Adminbereich |
| HTTP-Anfrage | Maximal 12 MiB einschließlich Kodierung, zusätzlich bestehende strengere technische Grenzen beachten |

ReportDocument v1 mit report_type=feedback, leerem header und stabilen Abschnittsschlüsseln verwenden. finalization.author.id=firedash-tablet, display_name=FireDash iPad, finalized_at als Clientzeit. Kein Unterschriftsanhang. Serverzeit bestimmt Eingang und Fristen. Server prüft das Feedbackprofil zusätzlich zum unveränderten Dokumentvertrag. Alle Anhänge müssen eindeutig der Galerie zugeordnet sein.

Bilder auf dem iPad aus orientierten Pixeln neu als JPEG kodieren. Vor Hashbildung und Verschlüsselung EXIF, GPS, XMP, IPTC, Vorschaubilder und Originaldateinamen entfernen. Server prüft JPEG, Grenzen und unerlaubte Metadaten vor Annahme. Sichtbare Bildinhalte verbleiben in der Verantwortung des Meldenden.

Bei unklarem Versandstatus nur das verschlüsselte Paket und nötige Wiederholungsdaten im bestehenden geschützten Gerätespeicher halten. Identische Bytes erneut verwenden. Nach Bestätigung, endgültigem Abbruch, Entkopplung oder spätestens nach 24 Stunden lokale Kopie und temporäre Vorschauen löschen. Bei Ablauf ohne Bestätigung keine erfolgreiche Annahme behaupten. Keine lokale Ticketchronik. Originale in der persönlichen Fotomediathek bleiben unberührt.

## 4. API und kryptografische Trennung

- POST /api/v1/tablet/feedback-submissions
- GET /api/v1/tablet/feedback-submissions/<uuid>/status – UUID ist die clientseitige submission_id.
- Bestehende authentifizierte Tablet-Konfiguration um eine optionale Feedbackfähigkeit mit öffentlichem Schlüssel, kid, Limits und Frist ergänzen. Bei fehlender Unterstützung kein Versand und kein Mail-Fallback.
- Aktive berechtigte Installation mit gültiger Fahrzeugzuordnung verlangen. Abteilung und Station serverseitig ermitteln und gegen den geschützten Kontext prüfen. Keine frei wählbare Zielabteilung, Personal-ID oder Empfängeradresse.
- Bestehende JWE-Primitive RSA-OAEP-256 und A256GCM verwenden. Getrenntes Feedback-Schlüsselpaar und geschützter typ=firedash-feedback+jwe. Eigene strikte Headerliste ohne recipient_personnel_id. submission_id, report_id, Installation, Abteilung und Station authentifiziert binden. Beide APIs lehnen Pakete des jeweils anderen Zwecks ab, auch bei verändertem äußeren Routing. report_type=feedback im Reporteingang reservieren. Bestehende gültige Berichte bleiben kompatibel.
- Erstannahme liefert 201, accepted und eine serverseitige Ticket-UUID. Identische Wiederholung liefert 200 mit gleicher Referenz. Gleiche ID mit anderem Paket ergibt 409. Eindeutigkeit in PostgreSQL erzwingen. Identische Wiederholungen vor der Quotenprüfung erkennen. Status nur für dieselbe weiterhin berechtigte Installation im ursprünglichen Kontext. Keine Inhalte, Zuweisung oder Bearbeitungsdaten zurückgeben. Unbekannte oder fremde IDs einheitlich mit 404 beantworten.
- Nach Löschung liefert ein erkannter identischer Replay nur eine neutrale endgültige Empfangsbestätigung ohne Ticketdaten. Keine Neuanlage und keine Mail. Geschützte Einreichungszeit mit begrenzter Uhrabweichung prüfen. Unbekannte Pakete älter als 24 Stunden zurückweisen, damit alte Pakete nach Ablauf der Replay-Frist kein Ticket erneut erzeugen.
- Bestehende Ratenbegrenzung und sichere Fehlerausgaben übernehmen. Größe vor aufwendiger Verarbeitung begrenzen. Keine Paketdaten, URL-Parameter mit Inhalten oder Rohfehler protokollieren.

## 5. Persistenz und Konsistenz

Eine Django-App apps.feedback mit eigener Migration. Verschlüsselte Inhalte in PostgreSQL, keine zusätzlichen dauerhaften Dateipfade. Keine Abhängigkeit von Report-Spool, Report-Expiry, Report-Tombstones oder Report-Portalsitzungen.

| Modell | Inhalt |
|---|---|
| FeedbackTicket | UUID, Abteilung, Herkunftsstation, technische Installation, Zeitpunkte, Status, Bearbeiter, Version, Anhangzahl, verschlüsselter Betreff und Abschlussvermerk |
| FeedbackPayload | 1:1, unveränderliches verschlüsseltes Originaldokument mit Anhängen und Integritätsdaten |
| FeedbackNotification | Ein Auftrag je Ticket und Empfängerkonto, Status, Versuche, nächster Versuch, fester Fehlercode |
| FeedbackPolicy | Eine Zeile je Abteilung, Löschfrist und synchronisierte Speicherbelegung |
| FeedbackReplay | Eindeutiger zweckgebundener HMAC über Installation und submission_id, Paketprüfwert, während der Lebensdauer Ticketverweis, danach nur minimierte Sperrdaten und Ablaufzeit |

Nach Transportvalidierung Originalbytes ohne fachliche Änderung mit bestehender Anwendungsschlüsselverwaltung verschlüsseln. Eigene Kontexte für Payload, Betreff und Vermerk an Abteilung, Ticket und Feld binden. Schlüsselversionen und Rotation berücksichtigen. Keine langfristige Bindung gespeicherter Tickets an den Transport-Privatschlüssel. Listen lesen keine Bildpakete.

Annahme, Replay-Schutz, Quotenbuchung, Audit und Mailaufträge in einer Transaktion. Startwert 1 GiB verschlüsselte Nutzdaten je Abteilung. Quotenprüfung unter Sperre. Bei vollem Speicher keine bestehende Meldung verdrängen. Verständliche Ablehnung und Hinweis im Adminbereich. Externe Mailzustellung erst nach Commit.

## 6. Berechtigungen und Portal

Administration → Feedback / Tickets. Bestehende Admin-Sitzung mit MFA und CSRF-Schutz. Jede Anfrage prüft aktives Konto und aktive Abteilungsadmin-Mitgliedschaft im Ticketmandanten. Systemadministratoren bleiben auch mit zusätzlicher Mitgliedschaft ausgeschlossen. Eine Stationsrolle allein, temporärer Stationszugriff oder technische Superuser-Rechte gewähren keinen Zugriff. Dieselbe Regel gilt für Navigation, Liste, Aktionen, Einstellungen, Vorschauen, Downloads und Mailauswahl.

Liste mit 25 Einträgen je Seite, neueste zuerst, Statusfilter, Referenz, Betreff, Eingang, Station, Status, Bearbeiter und Anhangzahl. Keine technische Installationskennung in der Standardansicht. Gemeinsamen Berichtskörper aus dem bestehenden Template extrahieren. Layout, Felder, Tabellen, Galerie und JPEG-Darstellung beibehalten. Feedback verwendet eigene autorisierte Bildrouten und Bearbeitungskarte. Keine dauerhaften öffentlichen URLs. Antworten mit Inhalten und Bildern erhalten Cache-Control: private, no-store. Downloads erhalten neutrale Dateinamen. Extern gespeicherte Downloads unterliegen der Löschorganisation der Abteilung.

## 7. Bearbeitung

| Aktion | Ergebnis |
|---|---|
| Annahme | OPEN, ohne Bearbeiter |
| Übernehmen oder zuweisen | IN_PROGRESS, aktiver berechtigter Administrator derselben Abteilung |
| Bearbeiter wechseln | IN_PROGRESS, neue gültige Zuweisung |
| Freigeben | OPEN, Zuweisung entfernen |
| Abschließen | Aus OPEN oder IN_PROGRESS nach CLOSED, Abschlusszeit serverseitig setzen, optionaler Vermerk |
| Wiedereröffnen | OPEN, Abschlusszeit, Vermerk und Zuweisung löschen |
| Löschen | Jeder Status, ausdrückliche Bestätigung mit Ticketreferenz |

Alle berechtigten Abteilungsadministratoren können unabhängig von der Zuweisung handeln. Änderungen mit Zeilensperre und Versionsvergleich absichern. Bei veraltetem Stand 409 und neu laden. Bei Rechteverlust sofort Zugriff entziehen, ausstehende Benachrichtigungen unterdrücken und offene Bearbeitung freigeben. Geschlossene Tickets bleiben geschlossen, ungültige Zuordnungen entfernen.

## 8. Benachrichtigungen

Bei Erstannahme je aktivem berechtigtem Abteilungsadministrator einen eindeutigen Auftrag erzeugen. Aktuelle Berechtigung und registrierte Kontoanschrift unmittelbar vor Versand erneut prüfen. Bestehende Provider-Auflösung verwenden. Keine Report-Empfängerliste und keine Report-Domainbeschränkung. Keine globale Lockerung anderer Mailregeln.

Betreff „Neues Feedback in FireDash“. Inhalt „In Ihrer Abteilung wurde eine Rückmeldung eingereicht. Sie finden diese in der FireDash-Verwaltung unter Administration → Feedback.“ Keine Links, Tokens, Ticketreferenzen, Inhalte, Anhänge oder Herkunftsdaten.

Fehlende Konfiguration oder kein berechtigter Empfänger verhindert die Annahme nicht. Versandproblem im Portal anzeigen. Maximal drei Versuche bei eindeutig temporären Fehlern. Ungewisse Zustellung gesondert markieren und nicht blind wiederholen. Keine neuen Sendungen nach Löschung. Bereits übergebene E-Mails können nicht zurückgerufen werden. Versanddaten spätestens mit dem Ticket entfernen.

## 9. Aufbewahrung und Löschung

**Änderung gegenüber v1.0:** Automatische Löschung ist voreingestellt. Unbegrenzte Speicherung entfällt im vorgeschlagenen Standardumfang.

| Daten | Frist und Verhalten |
|---|---|
| CLOSED | Standard 30 Tage nach letztem Abschluss. Je Abteilung 1–365 Tage einstellbar. |
| OPEN und IN_PROGRESS | Keine automatische Löschung. Ab 90 Tagen seit Eingang in der Liste zur Prüfung markieren. Abteilung prüft monatlich die weitere Erforderlichkeit und schließt oder löscht erledigte Meldungen. |
| Wiedereröffnung | Frist entfällt. Erneuter Abschluss startet die dann geltende Frist. |
| Manuelle Löschung | Unmittelbar nach Bestätigung, unabhängig von Status und Frist. |
| Replay-Sperre | 30 Tage nach Löschung, danach automatisch entfernen. Keine Inhalte, Namen, Klartext-Gerätekennungen oder Ticketverweise. |
| Audit | Bestehende dokumentierte Auditfrist und Zugriffsregeln, keine zusätzliche unbefristete Feedbackhistorie. |
| Sicherungen | Bestehende reguläre Sieben-Tage-Rotation. Sonderkopien und tatsächlich aufbewahrte ältere Sicherungen separat berücksichtigen. |

Die Abteilungsfrist gilt auch für bereits abgeschlossene Tickets. Vor Verkürzung Anzahl bereits fälliger Tickets anzeigen und Bestätigung verlangen. Berechnung in UTC mit vollen 24-Stunden-Tagen. Täglich in begrenzten Gruppen löschen, regulär spätestens 24 Stunden nach Fälligkeit. Unter Sperre Status, Abschlusszeit und aktuelle Richtlinie erneut prüfen. Gleichzeitige Wiedereröffnung darf kein offenes Ticket verlieren.

Die Löschtransaktion entfernt Ticket, Dokument, JPEGs, Betreff, Vermerk, Zuordnung, Herkunftsbezug, Benachrichtigungen und sonstige Inhaltskopien. Speicher freigeben, minimierte Sperre setzen und Audit schreiben. Fehler führen zum vollständigen Rollback. Manuelle Fehler sichtbar melden, automatische Löschung wiederholen und anhaltende Fehler im Betrieb anzeigen. Keine Erfolgsmeldung vor Commit.

Die Löschung aus PostgreSQL bewirkt keine garantierte sofortige physische Überschreibung von Datenbankseiten, WAL oder verschlüsselten Sicherungen. Keine zusätzlichen Klartextkopien erzeugen. Die bestehenden 48-/96-Stunden-Regeln für Einsatzberichte gelten nicht.

## 10. Backup, Wiederherstellung und Betrieb

Datenbankdump und verschlüsselte Sicherung der notwendigen dauerhaften Schlüssel verwenden. Schlüsselbestand, Rotation und Wiederherstellung einschließlich Feedback-Kontexten prüfen. Keine zusätzliche Validierung bei jeder stündlichen Sicherung. Isolierter Restore prüft Entschlüsselbarkeit, Bindungen und Integrität lesend, unabhängig von aktuellen Formularregeln.

**Löschungen nach dem Sicherungszeitpunkt:** Eine ältere Datenbank kann bereits gelöschte Tickets und frühere Mailaufträge enthalten. Die darin gespeicherte Replay-Sperre allein genügt nicht. Vor öffentlicher Freigabe im bestehenden Wartungsmodus fällige Tickets bereinigen, spätere Löschungen anhand eines unabhängig verfügbaren, geschützten Löschprotokolls nachziehen und wiederhergestellte offene oder ungewisse Mailaufträge stilllegen. Nur die zum Abgleich erforderlichen Ticketkennungen und Löschzeitpunkte getrennt für das tatsächlich wiederherstellbare Zeitfenster vorhalten. Keine Inhalte exportieren.

Für v1 genügt ein dokumentierter manueller Abgleich aus vorhandener unabhängiger Evidenz. Fehlt diese, bleibt Feedback einschließlich Mailversand gesperrt, bis der Verantwortliche den Bestand geklärt oder die betroffenen Daten zur Löschung freigegeben hat. Kein automatisches Wiedererscheinen im Portal. Die isolierte Prüfung verändert keine Daten. Bereinigung erst nach bestätigter Übernahme.

Ein Management-Command process_feedback mit systemd-Timer alle fünf Minuten. Mail in begrenzten Gruppen, tägliche Fristbereinigung und Entfernung abgelaufener Sperren. In Installation, Recovery-Wartungssperre, kontrollierte Freigabe und Betriebsprüfung integrieren. Keine neuen externen Dienste.

## 11. Audit und Abnahme

Audit für Annahme, Übernahme, Freigabe, Wechsel, Rechteentzug, Abschluss, Wiedereröffnung, manuelle und automatische Löschung sowie Richtlinienänderung. Nur erforderliche technische Referenzen, Akteur, Zeitpunkt und Aktionscode. Keine Texte, Bilder, Empfängeradressen, Geheimnisse oder freien Fehlertexte. Bestehende Auditdaten auf mögliche ungewollte Einsicht durch andere Rollen prüfen.

Gezielte Abnahme mit synthetischen Daten:

- Swift → Server und Fake-iPad → Server mit Text allein und mit Bildern. Metadatenentfernung, Limits, Finalisierung und Status nach Verbindungsabbruch prüfen.
- Falscher JWE-Zweck, ungültige Integrität, fremde Installation, fremder Mandant, ausgeschlossene Rollen und direkter Bildzugriff werden abgewiesen.
- Gleichzeitige Wiederholungen erzeugen genau ein Ticket und einen Auftrag je Empfänger. Wiederholung nach Löschung erzeugt kein neues Ticket. Speicherlimit auch unter Konkurrenz prüfen.
- Übernahme, Wechsel, Freigabe, Rechteentzug und Konfliktfälle prüfen. Mailausfall verliert kein Ticket. Keine sensiblen Inhalte in Mail, Logs oder Audit.
- Friständerung, Grenzzeitpunkt, Wiedereröffnung, manuelle Löschung, Fehler und Wiederholung prüfen. Nach Löschung Datenbank, Portal, Bildrouten, lokale Kopien und Mailaufträge kontrollieren.
- Verschlüsseltes Backup vor einer Löschung wiederherstellen. Nachweisen, dass gelöschte Inhalte und alte Mailaufträge nicht wieder freigegeben werden. Schlüsselrotation und fehlende Löschevidenz testen.
- Bestehenden Report Transfer visuell und funktional prüfen. Gezielte lokale Tests, vollständige Hosted CI, unabhängiges Security Review und praktische Alpha-Abnahme vor Freigabe.

## 12. Umsetzung und Freigabe

FEEDBACK-01 liefert Server, API-Vertrag, Adminportal, Speicher, Mail und Löschlogik. FEEDBACK-02 liefert parallel die iPad-Integration nach gemeinsam festgelegtem Transportvertrag und Testvektor. FEEDBACK-03 umfasst unabhängiges Review und praktische Abnahme.

Zeitbox für Tag 1: einreichbares, lesbares, bearbeitbares und löschbares Ticket auf Alpha. Bei Zeitüberschreitung bleibt die Funktion für Echtdaten deaktiviert. Sicherheits- und Löschanforderungen bleiben bestehen. Keine neue allgemeine Ticketplattform.

Vor Umsetzung bestätigen: Ersatz des alten Mailformulars, automatische Löschung nach 30 Tagen mit Bereich 1–365, organisatorische Prüfung offener Tickets und Verfahren zum Löschabgleich nach Restore. Vor Echtbetrieb zusätzlich die unabhängige Verfügbarkeit der Löschevidenz oder das beschriebene Sperrverfahren nachweisen.

Rechtsgrundlage für die Datenschutzprüfung: [DSGVO, insbesondere Art. 5, 6, 13, 17, 25 und 32](https://eur-lex.europa.eu/eli/reg/2016/679/oj?locale=de).
