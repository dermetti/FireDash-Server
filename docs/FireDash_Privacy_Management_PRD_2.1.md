# Product Requirements Document

# FireDash Privacy Management

**Version:** 2.1  
**Stand:** 12.12.2026  
**Status:** Konsolidierter Implementierungsentwurf – Architekturentscheidungen F-01 bis F-06 freigegeben; Detailanalyse offen  
**Komponenten:** FireDash-Server und FireDash-App  
**Priorität:** Beta-relevantes Feature

Dieses PRD ersetzt Version 2.0 und sämtliche vorherigen Entwürfe zum FireDash-Datenschutzportal. Es konsolidiert die freigegebenen Architekturentscheidungen F-01 bis F-06. Nicht abschließend entschiedene Details sind in Abschnitt 31 gekennzeichnet. Die Freigabe der Architekturentscheidungen ersetzt keine Implementierungs-, Rechts- oder Beta-Freigabe.

---

## 1. Zielsetzung

FireDash erhält ein integriertes, mandantenfähiges Datenschutzmanagement zur digitalen Einholung, Dokumentation, Verwaltung und zum Widerruf personenbezogener Einwilligungen.

Das System soll unterschiedliche rechtliche und organisatorische Rahmenbedingungen verschiedener Feuerwehren abbilden, ohne eine generelle Einwilligungspflicht für sämtliche FireDash-Installationen vorauszusetzen.

Neben der Einholung von Einwilligungen dient das Datenschutzportal der administrativen Übernahme neuer Personen sowie dem nachträglichen Abgleich bereits vorhandener personenbezogener Datenbestände.

### 1.1 Grundprinzipien

- Keine Benutzerkonten für Feuerwehrmitglieder oder externe Funktionsträger.
- Kontoloser Portalzugang mittels Magic Links.
- Individuell konfigurierbare Formulare je Department.
- Einwilligungen können unabhängig von aktuellen und zukünftigen Funktionen erteilt werden.
- Fehlende digitale Einwilligungen führen grundsätzlich nicht zur Sperrung operativer Funktionen.
- Departments können festlegen, für welche Data Scopes digitale Einwilligungen erwartet werden.
- Explizite Ablehnungen und Widerrufe werden im aktuellen Serverdatenbestand unmittelbar wirksam; für bereits aktive Publikationen und lokale Tablet-Daten gelten die ausdrücklich akzeptierten Übergangslimitationen gemäß Abschnitten 19 und 20.
- Keine automatische Anlage operativer Personal- oder Telefonbuchdatensätze aufgrund einer Einwilligung.
- Konsequente Verknüpfung zusammengehöriger Datenschutz- und operativer Datensätze.
- Wiederverwendung bestehender FireDash-Komponenten und UI-Konventionen.
- Vollständige Mandantentrennung.

### 1.2 Abgrenzung

Nicht Bestandteil dieses Features sind:

- Reguläre Benutzerkonten für Mitglieder.
- Automatische Zuweisung dienstlicher Funktionen oder Führungsberechtigungen.
- Automatische rechtliche Bewertung der Zulässigkeit einer Datenverarbeitung.
- Einwilligungsmanagement für Gesundheits- und Expositionsdaten.
- Ein allgemeines Aufgaben- oder Ticketsystem.
- Eine zusätzliche Offline-Lease für Datenschutzdaten.
- Department-übergreifende Datenschutzidentitäten.
- Separate Consent- oder Privacy-Publikationen, zusätzliche Privacy-Revisionsprotokolle und neue Privacy-Leases.
- Rollback historischer Personal- und Telefonbuchpublikationen; diese Dataset-Typen verwenden Fail Forward.
- Allgemeiner Umbau des Publication-Systems oder der Tablet-Autorisierung.
- Sonstige Arbeitspakete aus dem FireDash Project Handoff, insbesondere PRIVACY-01-Restabnahmen, Bildmetadaten (PRIVACY-02) und lokale Berichtsaufbewahrung.

Die Entfernung der Berichtsempfänger-E-Mail-Adresse aus dem Tablet-Personaldatensatz erfolgt als paralleles, separat implementiertes und abgenommenes Arbeitspaket. Das Zielbild dieses PRD setzt dessen Ergebnis voraus; keine doppelte Implementierung.

---

## 2. Bestehende Architektur und Integrationsgrundlagen

Die Implementierung orientiert sich an den vorhandenen FireDash-Komponenten:

| Komponente | Verwendung |
|---|---|
| Department und Station | Mandantentrennung und organisatorische Zuordnung |
| Person | Bestehende Personalverwaltung |
| PhonebookEntry | Bestehendes Telefonbuch |
| Outbound Mail | Einladungen, Magic Links und Bestätigungsmails |
| Report Transfer | Referenz für Magic-Link-Authentifizierung |
| EULA Management | Referenz für Dokumentendarstellung, Versionierung und Downloads |
| Publications | Bereinigtes Staging und Fail Forward für Personal- und Telefonbuchdaten |
| Audit | Nachvollziehbarkeit administrativer und personenbezogener Entscheidungen |
| Maintenance | Wiederkehrende Konsistenzprüfungen und Bereinigung |
| Overview | Attention Grabber |
| Department System Settings | Datenschutzbezogene Konfiguration |
| Tablet Authorization | Unveränderte Offline-Lease und bestehender Synchronisationsvertrag |

Vor Implementierungsbeginn ist der aktuelle Repository-Stand hinsichtlich bereits vorhandener Services, UI-Komponenten und Datenmodelle zu prüfen.

Neue Parallelstrukturen sind zu vermeiden.

---

## 3. UI-Architektur und Navigation

Die administrative Oberfläche muss dem bestehenden `FireDash_UI_Styleguide.md` entsprechen.

Insbesondere gelten:

- Attention-first-Overview.
- Einheitliche Page Header.
- Semantische Statusdarstellung mit Text.
- Serverseitig gefilterte und paginierte Tabellen.
- Keine unnötigen Statistik-Dashboards.
- Keine redundanten Verwaltungsansichten.
- Bootstrap-/HTMX-Modals für kurze, fokussierte Interaktionen.
- Separate Seiten für komplexere Konfigurationen.
- Vollbreite Settings Cards mit eigenen Speichervorgängen.

### 3.1 Navigation

Das Datenschutzmanagement erhält lediglich zwei eigene Verwaltungsansichten:

**Datenschutz**

- Übersicht
- Portal-Builder

Die Datenschutzübersicht ist der zentrale Arbeitsbereich für:

- Bestehende personenbezogene Daten.
- Einladungsliste.
- Einladungsversand.
- Einwilligungsstatus.
- Identitätskonsolidierung.
- Verfügbare Datenübernahmen.
- Einwilligungsnachweise.
- Bereinigungszustände.

Es werden keine separaten Menüpunkte für Einladungen, Identitätszuordnungen, Widerrufe oder Bearbeitungsaufträge eingeführt.

### 3.2 Weitere Integrationen

| Vorhandene Ansicht | Erweiterung |
|---|---|
| Department Overview | Datenschutzbezogene Attention Grabber |
| Department System Settings | Verlinkte Datenschutzkonfigurationsseite |
| Personalverwaltung | Consent-Hinweise und Übernahmeformular |
| Telefonbuch | Consent-Hinweise, Personensuche und E-Mail-Feld |
| Publications | Bereinigtes Staging, Status und Schutz vor unzulässiger Neuaktivierung; kein Rollback personenbezogener Dataset-Typen |

---

## 4. Department Privacy Settings

### 4.1 Integration in System Settings

Die bestehenden Department System Settings erhalten eine neue Settings Card **Privacy / Datenschutz**.

Diese zeigt eine kompakte Zusammenfassung:

- Datenschutzportal aktiviert oder deaktiviert.
- Data Scopes mit erwarteter digitaler Einwilligung.
- Status des veröffentlichten Formulars.
- Relevante Aufbewahrungseinstellungen.

Die Card verlinkt auf eine separate Datenschutzkonfigurationsseite.

Das Navigations- und Seitenkonzept orientiert sich an der vorhandenen Outbound-Email-Konfiguration.

Die separate Seite besitzt einen eindeutigen Rücklink zu den Department System Settings.

### 4.2 Konfigurationsbereiche

Die Datenschutzkonfigurationsseite enthält folgende vollbreite Settings Cards:

**Datenschutzportal**

- Portal aktivieren oder deaktivieren.
- Zulässige persönliche E-Mail-Domains.
- Allgemeine Portaladresse.
- Verweis auf den Portal-Builder.

**Digitale Einwilligungen**

Je Data Scope wird konfiguriert, ob das Department eine über FireDash dokumentierte Einwilligung erwartet.

| Data Scope | Einstellbar |
|---|---|
| Personalverwaltung | Ja |
| Telefonbuch | Ja |
| Berichtsempfänger | Ja |

Standardmäßig ist keine digitale Einwilligung erforderlich.

Die Einstellung steuert Hinweise, Attention Grabber und administrative Onboarding-Prozesse. Eine fehlende digitale Einwilligung ist auch bei aktivierter Anforderung kein automatischer technischer Blocker.

Die Einstellung stellt keine automatische rechtliche Freigabe einer Verarbeitung dar.

**Operative Bereinigung**

Über die Datenschutzeinstellungen sind offene Datenbereinigungen und
Nachweise geschlossener Identitäten erreichbar. PM-08.3 entfernt die
operative Personalaufbewahrung und ersetzt sie durch das endgültige
Ausscheiden. Fristen für den Nachweis verbleiben in PM-12.

**Datenschutzidentitäten und Nachweise**

Konfiguration beziehungsweise Darstellung der Aufbewahrungsregeln für:

- Nicht abgeschlossene Einladungen.
- Datenschutzidentitäten.
- Einwilligungsnachweise.
- Ablehnungs- und Widerrufsnachweise.

**Weitere Aufbewahrungsinformationen**

Bereits vorhandene datenschutzrelevante Aufbewahrungseinstellungen werden gebündelt, soweit sie fachlich hierher gehören.

Nicht Department-seitig konfigurierbare Servervorgaben können schreibgeschützt angezeigt werden.

Die bestehende Tablet Authorization einschließlich Offline-Lease bleibt an ihrer bisherigen Position.

### 4.3 Aktivierung und Änderungen

Bei erstmaliger Aktivierung des Datenschutzportals oder Änderung der erwarteten Data Scopes wird ein vollständiger Bestandsabgleich ausgelöst.

Bestehende Personaldatensätze und Telefonbucheinträge dürfen dadurch nicht automatisch gesperrt oder gelöscht werden.

Eine konfigurierte Einwilligungserwartung ohne passenden veröffentlichten Einwilligungsblock muss als Konfigurationsproblem angezeigt werden.

Die Deaktivierung des Portals darf bereits dokumentierte Ablehnungen und Widerrufe nicht unwirksam machen. Ein alternativer Weg für Datenschutzanfragen und Widerrufe muss bestehen bleiben.

---

## 5. Consent Scopes und Statusmodell

### 5.1 Technische Data Scopes

| Scope | Bedeutung |
|---|---|
| `PERSONNEL` | Personalverwaltung und zugehörige Personaldatenpublikation |
| `PHONEBOOK` | Personenbezogene Telefonbucheinträge |
| `REPORT_RECIPIENT` | Verwendung personenbezogener E-Mail-Adressen zur Übermittlung von Berichtslinks |

Data Scopes definieren technische Verarbeitungsbereiche.

Sie sind keine Benutzerrollen und erteilen insbesondere keine Führungsberechtigungen.

### 5.2 Consent-Status

Es existieren genau drei wirksame Status:

| Status | Bedeutung |
|---|---|
| `UNDECIDED` | Keine explizite digitale Entscheidung vorhanden |
| `GRANTED` | Explizit zugestimmt |
| `DECLINED` | Explizit abgelehnt oder widerrufen |

`UNDECIDED` ist ausschließlich ein interner Systemstatus und keine Auswahlmöglichkeit im Mitgliederformular.

Bestehende operative Datensätze ohne Datenschutzverknüpfung besitzen implizit den Status `UNDECIDED`.

### 5.3 Auswertung der Department-Policy

| Status | Einwilligung nicht erwartet | Einwilligung erwartet |
|---|---|---|
| UNDECIDED | Neutral | Hinweis und Attention Grabber |
| GRANTED | Keine Einschränkung | Anforderung erfüllt |
| DECLINED | Scope-bezogener Blocker | Scope-bezogener Blocker |

Die Department-Policy ändert nicht den Consent-Status einer Person.

### 5.4 Entscheidungsmatrix

| Aktion | UNDECIDED | GRANTED | DECLINED |
|---|---|---|---|
| Manuelle Personalanlage | Erlaubt | Erlaubt | Blockiert |
| Regulärer Personalimport | Erlaubt | Erlaubt | Blockiert |
| Personalübernahme aus Portal | Nicht verfügbar | Erlaubt | Blockiert |
| Manuelle Telefonbuchanlage | Erlaubt | Erlaubt | Blockiert |
| Telefonbuchübernahme aus Portal | Nicht verfügbar | Erlaubt | Blockiert |
| Regulärer Telefonbuchimport | Erlaubt | Erlaubt | Blockiert |
| Aufnahme in neue Personaldatenpublikation | Erlaubt | Erlaubt | Blockiert |
| Aufnahme in neue Telefonbuchpublikation | Erlaubt | Erlaubt | Blockiert |
| Rollback von Personal- oder Telefonbuchpublikationen | Nicht verfügbar | Nicht verfügbar | Nicht verfügbar |
| Berichtsempfang | Bestehende Autorisierung | Bestehende Autorisierung | Blockiert |

Alle Prüfungen erfolgen bezogen auf den jeweils relevanten Scope. Die Matrix betrifft neue fachliche Verarbeitungen und Neuaktivierungen. Die ausdrücklich akzeptierte vorübergehende weitere Auslieferung der bereits aktiven Publikation richtet sich ausschließlich nach Abschnitt 19.3.

Die Scopes bleiben fachlich getrennt. `REPORT_RECIPIENT` begründet keine eigenständige Empfängerberechtigung ohne die bestehende operative Person und fachliche Autorisierung. Eine Ablehnung von `PERSONNEL` schließt die Person aus neuen Personalpublikationen aus, auch wenn eine Zustimmung für `REPORT_RECIPIENT` vorliegt. Eine Ablehnung von `REPORT_RECIPIENT` allein ändert die Personaleinwilligung nicht. Sie sperrt die Berichtsfunktion und entzieht eine vorhandene Commander-Eignung. Nach einer Ablehnung oder einem Widerruf von `PERSONNEL` muss die Berichtseinwilligung nach der Sperre ausdrücklich erneuert und die Commander-Eignung erneut administrativ zugewiesen werden (D-40). Eine Zustimmung für `PHONEBOOK` begründet keinen Personal- oder Berichtszugriff.

Eine fehlende Entscheidung bedeutet keine automatische datenschutzrechtliche Zulässigkeit. Die Verantwortung für alternative Rechtsgrundlagen verbleibt beim zuständigen Verantwortlichen.

Die Blockierung einer ausdrücklich abgelehnten Verarbeitung ist eine FireDash-Produktregel für die optionale Verarbeitung. Unabhängig bestehende zwingende gesetzliche Verarbeitungspflichten müssen gesondert behandelt werden. Ein allgemeiner administrativer Override wird nicht implementiert.

### 5.5 Entscheidungshistorie

Jede Änderung erzeugt ein unveränderbares Ereignis:

- `CONSENT_GRANTED`
- `CONSENT_DECLINED`
- `CONSENT_WITHDRAWN`

Ein Widerruf führt zum wirksamen Status `DECLINED`, bleibt jedoch historisch von einer ursprünglichen Ablehnung unterscheidbar.

Administratoren können keine digitale Einwilligung im Namen einer betroffenen Person erteilen.

### 5.6 Wirksame Entscheidung und unveränderbare Historie

Die unveränderbare Entscheidungshistorie (`ConsentEvent`) und eine direkt abfragbare Projektion des aktuell wirksamen Status (vorgeschlagen: `EffectiveConsent`) werden getrennt geführt. Erklärungsnachweis, Ereignisse und wirksame Entscheidungen werden innerhalb derselben Datenbanktransaktion konsistent gespeichert. Ein Fehler darf keinen teilweise wirksamen Widerruf oder Nachweis ohne entsprechende Entscheidung hinterlassen.

Entscheidungen müssen auch für stabile Einwilligungszwecke ohne technischen Scope erhalten und widerrufbar bleiben. Die technische Scope-Auswertung leitet sich aus der gültigen Zweck- und Versionszuordnung ab. Ein Bearbeitungs- oder Bereinigungszustand ist kein zusätzlicher Consent-Status.

---

## 6. Portal-Builder

Jedes Department erhält einen individuellen Formular-Builder.

### 6.1 Aufbau

Der Builder besteht aus einer einzigen Verwaltungsseite mit übersichtlichen, aufklappbaren Abschnitten:

1. Allgemeine Angaben und Präambel.
2. Datenschutzinformationen.
3. Einwilligungsblöcke.
4. Bestätigung und Widerruf.
5. E-Mail-Vorlagen.

Die Seite bietet folgende Hauptaktionen:

- Entwurf speichern.
- Mitgliedervorschau öffnen.
- Formularversion veröffentlichen.
- Veröffentlichte Versionen einsehen und herunterladen.

### 6.2 Konfigurierbare Inhalte

| Element | Beschreibung |
|---|---|
| Formulartitel | Individuelle Überschrift |
| Präambel | Einleitung und allgemeine Informationen |
| Verantwortlicher | Angaben zum Verantwortlichen |
| Datenschutzinformation | Versionierter Informationstext einschließlich der Kontaktangaben für Datenschutzanfragen (D-22) |
| Einwilligungsblöcke | Frei konfigurierbare Anzahl |
| Reihenfolge | Sortierbare Blöcke |
| Bestätigungstext | Erklärung zur verbindlichen Abgabe |
| Widerrufshinweise | Informationen zum späteren Widerruf |
| Einladungstext | E-Mail-Vorlage |
| Bestätigungsmail | E-Mail-Vorlage |

Die Identitätsfelder, Authentifizierungsanforderungen und grundlegenden Consent-Mechanismen sind systemseitig vorgegeben.

### 6.3 Einwilligungsblöcke

Jeder Block enthält:

- Stabile technische Einwilligungs-ID.
- Überschrift.
- Einwilligungstext.
- `accept_choice`: individueller Antworttext für Zustimmung.
- `decline_choice`: individueller Antworttext für Ablehnung.
- Zugeordnete Data Scopes.
- Reihenfolge.
- Versionsnummer.

Standardwerte:

- `accept_choice`: „Ich willige ein.“
- `decline_choice`: „Ich lehne ab.“

Die sichtbaren Antworttexte sind konfigurierbar. Ihre technische Bedeutung bleibt unveränderlich `GRANTED` beziehungsweise `DECLINED`.

Antworttexte müssen eine eindeutige Zustimmung beziehungsweise Ablehnung ausdrücken.

### 6.4 Scope-Zuordnung

Ein Block kann keinem, einem oder mehreren Data Scopes zugeordnet werden.

Jeder technische Data Scope darf innerhalb einer veröffentlichten Formularversion höchstens einem Einwilligungsblock zugeordnet sein.

Blöcke ohne technischen Scope dienen ausschließlich der Nachweisführung und lösen keine automatisierte operative Datenfreigabe aus.

Mehrere Scopes dürfen nur zusammengefasst werden, wenn der konkrete Erklärungstext die zugehörigen Verarbeitungszwecke tatsächlich umfasst und die rechtlichen Anforderungen an eine freiwillige, zweckgebundene Einwilligung erfüllt.

Die technische Scope-Zuordnung wird zusammen mit dem Erklärungstext versioniert.

### 6.5 Funktionsunabhängige Einwilligungen

Alle betroffenen Personen erhalten grundsätzlich dieselben veröffentlichten Einwilligungsblöcke.

Es findet keine dynamische Einschränkung anhand der aktuellen Führungsberechtigung oder dienstlichen Funktion statt.

Dadurch kann eine Person bereits vorsorglich in die Datenverarbeitung bei zukünftiger Funktionsübernahme einwilligen.

Die Einwilligung führt nicht automatisch zu einer operativen Datenerfassung.

### 6.6 Markdown

Fachliche Freitexte unterstützen Markdown.

Der Builder bietet eine Eingabeansicht und eine gerenderte Vorschau.

Die vorhandene EULA-Implementierung dient als Referenz für sichere Darstellung und Downloadfunktionen.

Ungeprüftes HTML, JavaScript, gefährliche Links und automatisch nachgeladene externe Inhalte sind zu unterbinden.

Die Markdown-Originaldateien bleiben erhalten.

### 6.7 Versionierung

Der Builder unterscheidet zwischen bearbeitbaren Entwürfen und unveränderbaren veröffentlichten Versionen.

Eine veröffentlichte Version umfasst:

- Vollständige Formularstruktur.
- Markdown-Originaltexte.
- Antworttexte.
- Einwilligungsdefinitionen.
- Scope-Zuordnungen.
- Konkrete Datenschutzinformationsversion.
- Veröffentlichungszeitpunkt.
- Verantwortlichen Administrator.
- SHA-256-Hash des kanonischen Dokumentinhalts.

Bei extern verlinkten Datenschutzinformationen muss die tatsächlich bereitgestellte historische Fassung nachweisbar sein. Ein veränderbarer URL allein reicht nicht aus.

Redaktionelle Änderungen dürfen bestehende Entscheidungen erhalten, wenn der Verarbeitungszweck und seine fachliche Reichweite unverändert bleiben. Die Veröffentlichung muss nachvollziehbar zwischen redaktioneller Änderung und neuer beziehungsweise wesentlich geänderter Zweckdefinition unterscheiden; die technische Ausgestaltung dieser Klassifizierung wird in der Detailarchitektur festgelegt.

Neue oder wesentlich erweiterte Verarbeitungszwecke benötigen eine entsprechende neue ausdrückliche Entscheidung. Frühere Zustimmungen dürfen nicht auf neu hinzugefügte Scopes übertragen werden. Für einen nicht entschiedenen neuen Zweck gilt `UNDECIDED`; bereits wirksame Ablehnungen der betroffenen Verarbeitung werden dadurch nicht aufgehoben.

Bereits dokumentierte Ablehnungen und Widerrufe bleiben unabhängig von einer Neuversionierung wirksam.

---

## 7. Datenschutzidentität

### 7.1 PrivacySubject

Es wird eine eigenständige Datenschutzidentität pro natürlicher Person und Department eingeführt.

Vorgeschlagene Modellbezeichnung: `PrivacySubject`.

| Feld | Beschreibung |
|---|---|
| `id` | Dauerhafte Privacy-UUID |
| `department_id` | Zugehöriges Department |
| `email` | Persönliche Portal-E-Mail-Adresse |
| `first_name` | Vorname, vor Erklärung optional |
| `last_name` | Nachname, vor Erklärung optional |
| `station_id` | Optionale Wachzuordnung |
| `created_at` | Erstellungszeitpunkt |
| `updated_at` | Änderungszeitpunkt |

Eine Privacy-Identität kann existieren, bevor ein Personaldatensatz oder Telefonbucheintrag vorhanden ist.

### 7.2 Verknüpfungen

Die bestehenden Modelle werden erweitert.

**Person**

- Optionale Referenz auf PrivacySubject.

**PhonebookEntry**

- Optionale Referenz auf PrivacySubject.
- Optionale personenbezogene E-Mail-Adresse.

Ein PrivacySubject kann innerhalb eines Departments mit einem aktiven Personaldatensatz und mehreren Telefonbucheinträgen verbunden sein.

Historische Personaldatensätze sind bei der Zuordnung zu berücksichtigen.

Bestehende Person- und Telefonbuch-UUIDs bleiben unverändert.

### 7.3 Identitätsgrundsätze

Die persönliche E-Mail-Adresse ist das primäre Zuordnungs- und Authentifizierungsmerkmal. Pro PrivacySubject wird genau eine aktuelle persönliche Portaladresse direkt im Feld `email` geführt (Variante A). Ein separates `PrivacyEmailBinding`-Modell und eine zusätzliche vollständige E-Mail-Zuordnungshistorie sind nicht vorgesehen.

Die Privacy-UUID ist der dauerhafte technische Identifier.

Die E-Mail-Adresse darf nicht als unveränderbarer Primärschlüssel verwendet werden.

Eine persönliche Portal-E-Mail-Adresse muss normalisiert und innerhalb des Departments eindeutig zugeordnet sein. Der zuständige Administrator verantwortet vor Aufnahme oder Änderung die Prüfung, dass die Adresse aktuell ist, persönlich zugeordnet ist und zur richtigen natürlichen Person gehört.

Gemeinschaftlich verwendete Funktionspostfächer sind nicht als persönliche Authentifizierungsadressen geeignet.

Die Privacy-UUID und die ausschließlich für das Portal verwendete E-Mail-Adresse werden nicht an Fahrzeugtablets verteilt.

E-Mail-Änderungen erfolgen über einen zentralen autorisierten administrativen Service. Dabei werden bisherige Grants und Portal-Sessions transaktional entzogen. Historische Erklärungen behalten die beim jeweiligen Erklärungsvorgang verwendete Adresse unverändert. Administrative Änderungen werden auditiert, ohne eine zusätzliche unnötige Historie alter E-Mail-Adressen anzulegen. Eine bekannte Neuvergabe einer Adresse an eine andere Person erfordert die Trennung von der bisherigen Identität; deren Nachweise und Entscheidungen werden nicht auf den neuen Inhaber übertragen. Die nicht bekannt gewordene externe Neuvergabe ist eine akzeptierte technische Limitation (Abschnitt 12.3).

### 7.4 Erzeugung

Ein PrivacySubject wird bei tatsächlichem Bedarf erzeugt, insbesondere:

- Aufnahme einer Person in die Einladungsliste.
- Zuordnung eines bestehenden operativen Datensatzes.
- Vorbereitung eines persönlichen Portalzugangs.

Eine vorsorgliche Migration sämtlicher Bestandsdaten zu PrivacySubjects ist nicht erforderlich.

Die Datenschutzübersicht muss jedoch auch nicht verknüpfte operative Datensätze berücksichtigen.

---

## 8. Datenschutzübersicht

### 8.1 Zielsetzung

Die Datenschutzübersicht ist keine reine Liste bereits vorhandener PrivacySubjects.

Sie bildet eine konsolidierte Sicht auf den gesamten relevanten personenbezogenen Datenbestand des Departments.

Berücksichtigt werden:

- Aktive Personaldatensätze.
- Personenbezogene Telefonbucheinträge.
- Fachlich berechtigte Berichtsempfänger.
- Personen der Einladungsliste.
- PrivacySubjects mit abgegebenen Erklärungen.

Zusammengehörige, eindeutig verknüpfte Datensätze werden gemeinsam dargestellt.

Nicht verknüpfte oder möglicherweise zusammengehörige Datensätze bleiben bis zur Konsolidierung sichtbar.

### 8.2 Seitenaufbau

**Page Header**

- Titel und Department-Kontext.
- Portalstatus.
- Aktuell veröffentlichte Formularversion.

**Attention-Bereich**

Nur tatsächlich vorhandene Handlungsbedarfe:

- Fehlende erwartete Einwilligungen.
- Ungeklärte Identitätszuordnungen.
- Verfügbare Datenübernahmen.
- Fehlgeschlagene Bereinigungen.

**Primäre Aktionen**

- Personen hinzufügen.
- Ausgewählte Personen einladen.

**Suche und Filter**

- Name.
- E-Mail-Adresse.
- Wache.
- Data Scope.
- Consent-Status.
- Einladungsstatus.
- Identitätszuordnung.
- Übernahmezustand.

**Ergebnistabelle**

| Person | Wache | Personal | Telefonbuch | Berichte | Bearbeitungsstatus | Aktionen |
|---|---|---|---|---|---|---|

Die produktive Tabelle kann entsprechend dem vorhandenen Styleguide sekundäre Informationen unter dem primären Namen gruppieren.

Der Name verlinkt auf die personenbezogene Detailansicht.

Aktionen erfolgen über kontextbezogene Buttons beziehungsweise das bestehende Actions-Menü.

### 8.3 Statusdarstellung

Consent-Status und Bearbeitungszustände sind getrennt zu behandeln.

| Zustand | Darstellung |
|---|---|
| GRANTED | Zustimmung vorhanden |
| DECLINED | Abgelehnt beziehungsweise widerrufen |
| UNDECIDED, Einwilligung erwartet | Einwilligung fehlt |
| UNDECIDED, Einwilligung nicht erwartet | Neutral |
| Scope fachlich nicht relevant | Nicht relevant |
| Mögliche unklare Zuordnung | Zuordnung erforderlich |
| Zustimmung ohne operativen Datensatz | Übernahme verfügbar |
| Fehlgeschlagene Bereinigung | Bereinigung erforderlich |

Ein Bearbeitungszustand ist kein zusätzlicher Consent-Status.

Mehrere Handlungsbedarfe einer Person können gleichzeitig bestehen.

### 8.4 Personenbezogene Detailansicht

Die Detailansicht enthält:

- Vorname und Nachname.
- Persönliche E-Mail-Adresse.
- Wachzuordnung.
- Privacy-UUID, sofern vorhanden.
- Wirksame Consent-Status je Scope.
- Einladungs- und Versandstatus.
- Verknüpfte Personaldatensätze.
- Verknüpfte Telefonbucheinträge.
- Mögliche unverknüpfte Datensätze.
- Entscheidungshistorie.
- Historische Einwilligungsnachweise.
- Gegebenenfalls Bereinigungsstatus.

Mögliche Aktionen:

- Einladung vorbereiten.
- Einladung erneut versenden.
- E-Mail-Adresse korrigieren.
- Bestehenden Datensatz zuordnen.
- Zuordnungskonflikt klären.
- Personaldatensatz übernehmen.
- Telefonbucheintrag vorbereiten.
- Nachweis herunterladen.
- Fehlgeschlagene Bereinigung erneut ausführen.

Die operativen Übernahmeaktionen führen in die vorhandenen Personal- beziehungsweise Telefonbuchformulare.

Es wird keine zweite operative Personalverwaltung im Datenschutzbereich implementiert.

---

## 9. Attention Grabber und Bestandsabgleich

### 9.1 Allgemeine Department Overview

Die vorhandene Overview wird um tatsächliche datenschutzbezogene Handlungsbedarfe ergänzt.

Beispiele:

- „12 Personen ohne erforderliche digitale Einwilligung“
- „3 Identitätszuordnungen müssen geklärt werden“
- „5 neue Einwilligungen stehen zur Übernahme bereit“
- „1 Datenschutzbereinigung fehlgeschlagen“

Jeder Attention Grabber verlinkt direkt auf die entsprechend gefilterte Datenschutzübersicht.

Die Hinweise werden aus tatsächlichen Backend-Zuständen abgeleitet und sind keine separate Notification Inbox.

Mehrfachzählungen derselben eindeutig identifizierten Person innerhalb desselben Handlungsbedarfs sind zu vermeiden. Solange die Identität ungeklärt ist, werden Fälle beziehungsweise Datensätze statt vermeintlich eindeutiger Personen gezählt.

### 9.2 Fehlende Einwilligungen

Eine fehlende Einwilligung erzeugt Handlungsbedarf, wenn:

1. Ein relevanter operativer Datensatz vorhanden ist.
2. Das Department für dessen Scope eine digitale Einwilligung erwartet.
3. Keine eindeutige digitale Entscheidung zugeordnet ist.

Eine bereits ausgesprochene Ablehnung wird nicht als fehlende Einwilligung behandelt.

Die Einführung einer Einwilligungserwartung sperrt keine bestehenden Datensätze.

### 9.3 Gefilterte Arbeitsansicht

Der Attention Grabber „Fehlende Personaleinwilligungen“ öffnet die Datenschutzübersicht mit folgenden Filtern:

- Scope: `PERSONNEL`.
- Consent-Status: `UNDECIDED`.
- Aktive Personaldatensätze.
- Digitale Einwilligung wird erwartet.

Diese Ansicht unterstützt insbesondere:

- Suche und Wachfilter.
- Mehrfachauswahl.
- Ergänzung fehlender E-Mail-Adressen.
- Aufnahme in die Einladungsliste.
- Anzeige bereits versendeter Einladungen.
- Konsolidierung möglicher vorhandener Einwilligungen.

Analog gilt dies für `PHONEBOOK` und `REPORT_RECIPIENT`.

### 9.4 Einwilligungen ohne operativen Datensatz

Eine Zustimmung ohne korrespondierenden operativen Datensatz wird in der Datenschutzübersicht sichtbar gemacht.

Dabei ist zu unterscheiden:

| Situation | Behandlung |
|---|---|
| Möglicher vorhandener Datensatz | Zuordnung klären |
| Personalzustimmung ohne Personaldatensatz | Übernahme oder Bestandszuordnung anbieten |
| Telefonbuchzustimmung ohne Kontakt | Zur Übernahme verfügbar |
| Berichtsempfangszustimmung ohne Empfängeradresse | Ergänzung anbieten, sofern fachlich berechtigt |
| Zustimmung für zukünftige Funktion | Kein zwingender operativer Handlungsbedarf |

Ein Administrator kann bestätigen, dass für einen Scope aktuell keine operative Übernahme erforderlich ist.

Diese Feststellung verändert nicht den Consent-Status und löscht keine Zustimmung.

Bei einer späteren relevanten Daten- oder Funktionsänderung wird der Sachverhalt erneut bewertet.

Dadurch bleiben vorsorglich erteilte Einwilligungen nutzbar, ohne dauerhaft irrelevante Warnungen zu erzeugen.

---

## 10. Identity Reconciliation Service

### 10.1 Zielsetzung

Zusammengehörige personenbezogene Datensätze sollen nicht dauerhaft unverknüpft nebeneinander bestehen.

Es wird ein zentraler serverseitiger Identitätsabgleich implementiert.

Dieser arbeitet bidirektional:

- Von operativen Datensätzen zu PrivacySubjects.
- Von PrivacySubjects zu operativen Datensätzen.
- Zwischen möglicherweise doppelt angelegten PrivacySubjects.

### 10.2 Matching-Reihenfolge

| Priorität | Merkmal | Verhalten |
|---|---|---|
| 1 | Bestehende Privacy-UUID | Vorhandene Zuordnung verwenden |
| 2 | Explizit ausgewählter Bestandsdatensatz | Konfliktfreie direkte Verknüpfung |
| 3 | Eindeutige dienstliche E-Mail-Adresse und vollständiger übereinstimmender Name | Automatische Verknüpfung bei widerspruchsfreier Zuordnung |
| 4 | Identischer Vorname, Nachname und Wache | Verbindlicher administrativer Zuordnungsvorschlag |
| 5 | Identischer Name bei abweichender Wache | Möglichen Treffer zur Prüfung anbieten |
| 6 | Mehrere oder widersprüchliche Treffer | Persistenter Zuordnungskonflikt |
| 7 | Kein Treffer | Eigenständige Identität beziehungsweise Übernahme anbieten |

Namen werden für den Vergleich normalisiert.

Ähnliche Schreibweisen können als ergänzende Suchvorschläge dienen, dürfen aber keine automatische Verknüpfung auslösen.

Syntaktische E-Mail-Übereinstimmung allein reicht bei widersprüchlichen Identitätsmerkmalen oder neu vergebenen Adressen nicht zur automatischen Zusammenführung.

### 10.3 Konsolidierungsdialog

Der Dialog wird direkt aus der Datenschutzübersicht oder Personen-Detailansicht geöffnet.

Beide Datensätze werden gegenübergestellt.

**Operativer Datensatz**

- Vorname und Nachname.
- Wache.
- E-Mail-Adresse, sofern vorhanden.
- Führungsberechtigung beziehungsweise Funktion.
- Bestehende Datensatz-ID.

**Datenschutzdatensatz**

- Vorname und Nachname.
- Wache.
- Persönliche E-Mail-Adresse.
- Privacy-UUID.
- Einwilligungsstatus je Scope.

Der Administrator besitzt folgende Entscheidungsmöglichkeiten:

1. Beide Datensätze gehören zur selben Person.
2. Anderen vorhandenen Datensatz suchen und auswählen.
3. Es handelt sich um unterschiedliche Personen.

Bei bestätigter Identität wird eine UUID-Verknüpfung hergestellt.

Operative Daten werden nicht automatisch überschrieben.

Eine optionale Übernahme ergänzender Informationen erfolgt ausdrücklich und unter Berücksichtigung des jeweiligen Consent-Status.

### 10.4 Beispielworkflow

Ein Personaldatensatz wurde bereits manuell ohne E-Mail-Adresse angelegt.

Später wird die dienstliche E-Mail-Adresse separat in die Einladungsliste aufgenommen.

Das Mitglied meldet sich an und gibt seine Einwilligungen ab.

FireDash erkennt die Übereinstimmung von Vorname, Nachname und Wache.

Das System erzeugt einen Zuordnungsvorschlag.

Der Administrator bestätigt die Identität.

Der vorhandene Personaldatensatz wird mit dem PrivacySubject verknüpft.

Die ursprüngliche Person-UUID, Führungsberechtigungen, Wachzuordnungen und historischen Einsatzbezüge bleiben unverändert.

Eine erneute Personalanlage ist nicht erforderlich.

### 10.5 Manuelle Konsolidierung ohne automatischen Treffer

Auch ohne automatisch erzeugten Zuordnungsvorschlag muss eine administrative Suche möglich sein.

Aus jeder PrivacySubject-Detailansicht können geeignete bestehende Personal- und Telefonbuchdatensätze gesucht und zugeordnet werden.

Dadurch lassen sich insbesondere abweichende Schreibweisen, fehlende E-Mail-Adressen und zwischenzeitliche Wachwechsel auflösen.

### 10.6 Doppelte PrivacySubjects

Wird dieselbe natürliche Person versehentlich über mehrere E-Mail-Adressen erfasst, muss eine kontrollierte Konsolidierung der Datenschutzidentitäten möglich sein.

Dabei gilt:

- Keine automatische Konsolidierung widersprüchlicher Identitäten.
- Auswahl einer fortgeführten Privacy-UUID.
- Erhalt historischer Nachweise und ihrer ursprünglichen Identitätsangaben.
- Erhalt nachvollziehbarer Referenzen auf frühere UUIDs.
- Übertragung gültiger operativer Verknüpfungen.
- Widerruf nicht mehr zulässiger Portalzugänge.
- Konservative Auswertung widersprüchlicher Entscheidungen.

Historische Erklärungen dürfen bei der Konsolidierung nicht verändert werden.

Bei widersprüchlichen Zustimmungen und Ablehnungen ist die optionale Verarbeitung bis zur eindeutigen Klärung zu sperren.

### 10.7 Auslöser

Der Identitätsabgleich wird ausgeführt bei:

- Aufnahme in die Einladungsliste.
- Abgabe einer Erklärung.
- Änderung personenbezogener Identitätsmerkmale.
- Personalanlage und Personaländerung.
- Personal-CSV-Import.
- Telefonbuchanlage und Telefonbuchänderung.
- Übernahme aus dem Datenschutzportal.
- Aktivierung des Datenschutzportals.
- Änderung relevanter Department-Einstellungen.

Zusätzlich erfolgt eine regelmäßige Konsistenzprüfung über die vorhandene Maintenance-Infrastruktur.

### 10.8 Persistenz ungeklärter Fälle

Erkannte Zuordnungskonflikte bleiben sichtbar, bis sie ausdrücklich geklärt wurden.

Ein Administrator kann eine vorgeschlagene Übereinstimmung verwerfen.

Eine verworfene Zuordnung wird dokumentiert, damit derselbe unveränderte Sachverhalt nicht fortlaufend erneut angezeigt wird.

Ändern sich relevante Identitätsmerkmale, ist eine erneute Prüfung möglich.

Bei möglichen Identitätskonflikten mit einer bereits bekannten Ablehnung darf die betroffene neue Datenfreigabe nicht ungeprüft erfolgen.

Eine lediglich fehlende Einwilligung ist davon ausdrücklich zu unterscheiden.

---

## 11. Einladungsliste und Einladungsversand

### 11.1 Aufnahme von Personen

Die gesamte Einladungsverwaltung erfolgt in der Datenschutzübersicht.

Die Aktion „Personen hinzufügen“ bietet vier Quellen:

- Manuelle Einzeleingabe.
- CSV-Import.
- Auswahl bestehender Personaldatensätze.
- Auswahl bestehender personenbezogener Telefonbucheinträge.

Es werden keine separaten Einladungsaktionen in der Personal- und Telefonbuchverwaltung eingeführt.

Dort vorhandene Hinweise verlinken auf die entsprechende gefilterte Datenschutzübersicht.

### 11.2 CSV-Import

Minimales Format:

```csv
email,station
max.mustermann@feuerwehr.example,Bramfeld
lisa.musterfrau@feuerwehr.example,
```

Die Spalte `email` ist erforderlich.

Die Spalte `station` ist optional.

Der Import unterstützt:

- Validierung.
- Normalisierung.
- Duplikaterkennung.
- Auflösung vorhandener Stationen.
- Vorschau.
- Explizite Bestätigung.

Wiederholte Importe dürfen keine doppelten Datenschutzidentitäten erzeugen oder bestehende Entscheidungen überschreiben.

### 11.3 Auswahl vorhandener Datensätze

Im Auswahlworkflow können Personal- und Telefonbuchdatensätze gesucht, gefiltert und per Mehrfachauswahl übernommen werden.

Bekannte Daten werden vorausgefüllt:

- Vorname.
- Nachname.
- Persönliche E-Mail-Adresse.
- Wache.

Fehlende E-Mail-Adressen können vor Aufnahme beziehungsweise Versand ergänzt werden.

Die Auswahl eines bestehenden Datensatzes stellt bei konfliktfreier Identität unmittelbar dessen Privacy-Verknüpfung her.

Damit wird eine spätere Konsolidierung möglichst vermieden.

Reine organisatorische Funktionskontakte ohne natürliche Person werden nicht zur persönlichen Einwilligung eingeladen.

### 11.4 Wachzuordnung

Die Wache kann bei manueller Eingabe, CSV-Import oder Auswahl eines bestehenden Datensatzes optional vorbelegt werden.

Eine vorbelegte Wache wird im Mitgliederformular vorausgewählt und kann korrigiert werden.

Fehlt die Vorauswahl, wird sie im Mitgliederformular abgefragt.

Die endgültige operative Wachzuordnung erfolgt administrativ.

Externe Funktionsträger können ohne operative Wachmitgliedschaft geführt werden.

### 11.5 Versand

Aufnahme in die Einladungsliste und tatsächlicher Versand sind getrennte Aktionen.

Einladungsmails enthalten ausschließlich die allgemeine, dauerhaft erreichbare Department-Portaladresse.

Sie enthalten keinen personalisierten Magic Link.

Magic Links werden erst durch die betroffene Person angefordert.

Versandstatus, Zeitpunkt und Fehlerzustände werden dokumentiert.

---

## 12. Kontoloser Portalzugang

### 12.1 Ablauf

1. Person öffnet die allgemeine Department-Portaladresse.
2. Person gibt ihre persönliche E-Mail-Adresse ein.
3. Server prüft die Adresse gegen die zugelassene Einladungsliste.
4. Bei zulässiger Zuordnung wird ein persönlicher Magic Link versendet.
5. Person öffnet den Link.
6. Person aktiviert den Zugang durch eine bewusste Benutzeraktion.
7. Eine temporäre personenbezogene Portal-Session wird eröffnet.

Dieser Workflow gilt für:

- Erstmalige Erklärung.
- Erneute Zustimmung.
- Änderung bestehender Entscheidungen.
- Widerruf.
- Einsicht und Download von Nachweisen.

Für die eigene Beta-Feuerwehr werden individuell zugeordnete dienstliche E-Mail-Adressen verwendet.

Andere Departments können geeignete persönliche E-Mail-Adressen entsprechend ihrer Konfiguration zulassen.

### 12.2 Sicherheitsanforderungen

Die bestehende Report-Transfer-Authentifizierung dient als technische Referenz.

Anforderungen:

- Kryptografisch zufällige Tokens mit mindestens 256 Bit Entropie.
- Ausschließliche Speicherung des Token-Hashes.
- Einmalige Verwendung.
- Standardgültigkeit: 60 Minuten.
- Tokenverbrauch durch bewusste POST-Aktion.
- Keine Tokenentwertung durch einfache GET-Aufrufe.
- Schutz vor automatischen E-Mail-Sicherheitsscannern.
- Getrennte Berechtigungsbereiche für Datenschutzportal und Berichtstransfer.
- CSRF-Schutz.
- Rate Limiting und Versandbegrenzung.
- Identische öffentliche Rückmeldung für bekannte und unbekannte Adressen.
- Schutz gegen Account Enumeration einschließlich relevanter Antwortzeitunterschiede.
- Sichere, HttpOnly-Session-Cookies.
- HTTPS.
- Cache-Control: no-store.
- Restriktive Referrer-Policy.
- Keine vollständigen Magic Links oder Tokens in Logs.
- Keine externen Tracking-Komponenten.
- Standardmäßiges Session-Inaktivitätslimit: 30 Minuten.
- Serverseitige Prüfung der aktuellen Zugangsberechtigung.

Der Magic Link bestätigt die Kontrolle über ein persönlich zugeordnetes Postfach, nicht unabhängig die amtliche Identität einer Person.

Bei einer E-Mail-Änderung müssen alte Zugangsfreigaben und Sessions entzogen werden.

### 12.3 Akzeptierte Limitation bei externen E-Mail-Adressen

FireDash kann eine nicht mitgeteilte externe Neuvergabe eines Postfachs nicht selbstständig erkennen. Eine erfolgreiche Magic-Link-Authentifizierung bestätigt nur die aktuelle Kontrolle des Postfachs. Der Administrator verantwortet die korrekte und aktuelle Zuordnung, insbesondere vor Aufnahme und bei bekannt gewordenen Änderungen.

Bei einer FireDash bekannten Neuvergabe muss die alte Zuordnung vor einem Zugang des neuen Inhabers aufgehoben und dessen Identität getrennt geführt werden. Alte Grants und Sessions sind zu entziehen; historische Nachweise bleiben bei der ursprünglichen Person. Ein unbemerkt extern neu vergebenes, im System noch unverändert zugeordnetes Postfach kann dagegen weiterhin Zugang zur bisherigen Identität vermitteln. Diese Grenze ist ausdrücklich dokumentiert und organisatorisch zu berücksichtigen. Eine zusätzliche Identitätsprüfung durch externe Mailanbieter oder ein separates E-Mail-Binding-Modell ist nicht Bestandteil des Features.

---

## 13. Öffentliches Mitgliederportal

### 13.1 Formularaufbau

Das Formular wird aus der veröffentlichten Department-Portalversion erzeugt.

Es enthält:

1. Titel und Präambel.
2. Angaben zum Verantwortlichen.
3. Datenschutzinformationen mit Downloadmöglichkeit.
4. Persönliche E-Mail-Adresse aus der Session.
5. Vorname.
6. Nachname.
7. Wachauswahl.
8. Sämtliche veröffentlichten Einwilligungsblöcke.
9. Bestätigungstext.
10. Verbindliche Bestätigungsaktion.

Datenschutzinformationen müssen auch ohne persönlichen Portalzugang erreichbar sein.

### 13.2 Identitätsfelder

Vorname und Nachname werden immer in separaten Feldern erfasst.

Beide Felder sind bei erstmaliger Erklärung erforderlich.

Ein vollständiger Name kann für Anzeige und Nachweis daraus generiert werden.

Ein automatisches Parsen vollständiger Namen ist nicht vorgesehen.

Die E-Mail-Adresse wird aus der authentifizierten Session übernommen und ist nicht frei editierbar.

Die Wache wird anhand der vorhandenen Department-Struktur ausgewählt.

### 13.3 Einwilligungsentscheidung

Jeder veröffentlichte Block besitzt genau zwei Antwortmöglichkeiten:

- Konfigurierter `accept_choice`.
- Konfigurierter `decline_choice`.

Bei einer erstmaligen Erklärung ist keine Antwort vorausgewählt.

Alle Blöcke müssen ausdrücklich beantwortet werden.

Eine vollständige Ablehnung sämtlicher Blöcke ist zulässig.

`UNDECIDED` ist keine sichtbare Antwortmöglichkeit.

Bei späterer Bearbeitung werden bereits wirksame Entscheidungen angezeigt. Neue oder wesentlich geänderte Blöcke müssen erneut ausdrücklich beantwortet werden, sofern für sie eine neue Erklärung benötigt wird.

### 13.4 Bestätigung

Die Person gibt ihren Vor- und Nachnamen an und bestätigt die Entscheidungen ausdrücklich.

Die Bestätigungsaktion erzeugt einen verbindlichen digitalen Erklärungsnachweis.

Die Namenseingabe wird nicht als qualifizierte elektronische Signatur bezeichnet.

Bei zwischenzeitlicher Veröffentlichung einer neuen Formularversion muss sichergestellt werden, dass ausschließlich der tatsächlich angezeigte und bestätigte Dokumentstand gespeichert wird.

---

## 14. Nachweisführung und Bestätigungsmails

### 14.1 Erklärungsnachweis

Jede bestätigte Erklärung speichert einen unveränderbaren Kernnachweis und
einen getrennten, eigenständig prüfbaren Identitätszusatz. Der Kern umfasst
Erklärungs- und Privacy-UUID, Department, Art, Reihenfolge und Verkettung,
UTC-Zeitpunkt, ursprünglich verwendete E-Mail-Adresse, Authentifizierungsart,
maßgebliche Portalversionen und Prüfsummen, Einwilligungstexte, Antworten,
Scopes und gegebenenfalls ursprüngliche Erteilungen. Der Identitätszusatz
enthält den bestätigten Namen und die historische Wache. Beim endgültigen
Ausscheiden wird der Zusatz einschließlich des Wiederholungs-Fingerabdrucks
entfernt. Der ursprüngliche Kern und seine Prüfsumme bleiben erhalten.
Der reduzierte Nachweis bleibt personenbezogen.

### 14.2 Downloads

Persönliche Nachweise sind als TXT und JSON für die authentifizierte Person und
autorisierte Department-Administratoren verfügbar. Geschlossene Identitäten
sind ausschließlich über die administrativen Datenschutzeinstellungen
erreichbar. JSON weist den unveränderten Kern, den geprüften Identitätszusatz
beziehungsweise dessen Entfernung und die jeweiligen Prüfsummen aus.

### 14.3 Bestätigungsmail

Eine erfolgreiche Erklärung kann asynchron eine Bestätigung auslösen. Sie
verwendet die allgemeine Portaladresse und den UTF-8-Anhang
`Datenschutzinformationen.txt` mit den ausschließlich maßgeblichen
veröffentlichten Datenschutzinformationen. Bei Widerruf gelten die
ursprünglichen Informationen der betroffenen Erteilungen. Identische
Versions- und Textpaare erscheinen einmal. Der Anhang enthält keine
individuellen Entscheidungen, Identitätsdaten oder Zugangsdaten.

Je kanonischer Familie sind höchstens fünf Bestätigungsversuche in 24 Stunden
möglich. Eine exakte Wiederholung erzeugt keine neue Nachricht. Fehler und
unklare Versandzustände sind endgültig und ändern die gespeicherte Erklärung
nicht. Adressänderung, Zugangsentzug und Schließung machen ausstehende
Bestätigungen ungültig.

---

## 15. Integration in die Personalverwaltung

### 15.1 Bestehende Funktionen

Manuelle Personalanlage und regulärer CSV-Import bleiben grundsätzlich erhalten.

Die Einführung des Datenschutzportals erzeugt keine verpflichtenden zusätzlichen E-Mail- oder Identitätsfelder im vorhandenen Personalanlageprozess.

Bekannte Ablehnungen und Zuordnungskonflikte sind entsprechend den zentralen Prüfregeln zu berücksichtigen.

### 15.2 Hinweise

Erwartet das Department eine digitale Personaleinwilligung, erhalten betroffene Datensätze ohne zugeordnete Entscheidung einen Hinweis.

Die Personalansicht zeigt einen zusammenfassenden Handlungsbedarf mit Link auf die gefilterte Datenschutzübersicht.

Die Einladung erfolgt ausschließlich dort.

Ist keine digitale Einwilligung für den Scope erforderlich, entfallen die Hinweise auf fehlende Entscheidungen.

### 15.3 Übernahme aus Datenschutzportal

Die bestehende Personalansicht erhält die Aktion:

**Aus Datenschutzportal übernehmen**

Die Auswahlliste enthält ausschließlich Personen mit wirksamem `GRANTED`-Status für `PERSONNEL`.

Bereits verknüpfte Personaldatensätze werden nicht erneut zur Neuanlage angeboten.

Existiert ein möglicher Bestandsdatensatz, muss zunächst die Konsolidierung beziehungsweise Identitätsklärung angeboten werden.

### 15.4 Korrektur- und Ergänzungsformular

Das bestehende Personalanlageformular wird mit den verfügbaren Angaben vorausgefüllt.

| Feld | Verhalten |
|---|---|
| Vorname | Vorausgefüllt, korrigierbar |
| Nachname | Vorausgefüllt, korrigierbar |
| Heimatwache | Vorausgefüllt, korrigierbar |
| Personalnummer | Optional, solange im Personalmodell vorhanden |
| Führungsberechtigung | Administrativ einstellbar |
| Berichtsempfängeradresse | Optional übernehmbar |
| Einwilligungsstatus | Schreibgeschützte Anzeige |

`display_name` wird entsprechend der bestehenden Personalimplementierung aus Vorname und Nachname generiert.

Es wird kein zusätzliches editierbares Anzeigenamenfeld eingeführt.

Die Personalnummer ist kein Identifier des Datenschutzportals und wird dort nicht abgefragt. Ihre spätere Abschaffung bleibt unabhängig von diesem Feature möglich.

Die Portal-E-Mail-Adresse darf über den einwilligungsbasierten Übernahmeprozess nur bei entsprechender Zustimmung für `REPORT_RECIPIENT` als Berichtsempfängeradresse übernommen werden.

Die Führungsberechtigung ist davon unabhängig administrativ festzulegen.

### 15.5 Import

Der Import erfolgt ausschließlich nach ausdrücklicher administrativer Bestätigung.

Unmittelbar vor dem Speichern werden geprüft:

- Aktueller Consent-Status.
- Department-Zugehörigkeit.
- Vorhandene Identitätsverknüpfungen.
- Mögliche Bestandsdatensätze.
- Bestehende Ablehnungen.

Nach erfolgreichem Import wird die Privacy-UUID dauerhaft mit dem Personaldatensatz verknüpft.

---

## 16. Integration in das Telefonbuch

### 16.1 Datenmodell

Personenbezogene Telefonbucheinträge erhalten:

- Optionale E-Mail-Adresse.
- Optionale Privacy-UUID.

Die E-Mail-Adresse wird zunächst ausschließlich serverseitig verarbeitet.

Eine Erweiterung des Tablet-Telefonbuchformats um E-Mail-Adressen ist nicht Bestandteil dieses PRD.

### 16.2 Anlageformular

Das vorhandene Telefonbuchformular erhält eine optionale Suche:

**Person aus Datenschutzportal zuordnen**

Die Suche berücksichtigt ausschließlich Personen mit wirksamem `GRANTED`-Status für `PHONEBOOK`.

Suchkriterien:

- Vorname.
- Nachname.
- E-Mail-Adresse.
- Wache.

Die aktuelle Funktion ist kein zwingendes Suchkriterium, da Einwilligungen auch vorsorglich erteilt werden können.

Nach Auswahl werden vorhandene Angaben vorausgefüllt:

- Vorname.
- Nachname.
- E-Mail-Adresse.
- Organisationseinheit beziehungsweise Wache.

Der Administrator ergänzt:

- Funktion.
- Telefonnummer.
- Organisatorischen Geltungsbereich.

Die Anlage erfolgt ausschließlich bei tatsächlichem fachlichem Bedarf.

Telefonnummern normaler Mitglieder werden nicht vorsorglich erfasst.

### 16.3 Bestehende Kontakte

Manuelle Telefonbucheinträge bleiben möglich.

Reine Funktionskontakte können weiterhin ohne Personennamen und ohne Privacy-UUID geführt werden, sofern es sich tatsächlich um funktionsbezogene und nicht um verschleierte personenbezogene Kontakte handelt.

Bei bestehenden personenbezogenen Kontakten werden Consent-Status und Identitätszuordnung berücksichtigt.

Fehlende erwartete Einwilligungen erzeugen entsprechende Hinweise mit Link auf die Datenschutzübersicht.

Mehrere Telefonbucheinträge können demselben PrivacySubject zugeordnet werden.

Eine bekannte Ablehnung darf nicht durch Entfernen der Privacy-Verknüpfung oder erneute manuelle Anlage umgangen werden.

---

## 17. Widerruf und automatisierte Bereinigung

### 17.1 Mitgliederfunktionen

Nach erneuter Magic-Link-Authentifizierung kann die Person:

- Aktuelle Entscheidungen einsehen.
- Historische Erklärungen herunterladen.
- Bisher abgelehnte Einwilligungen erteilen.
- Einzelne erteilte Einwilligungen widerrufen.
- Sämtliche erteilten Einwilligungen widerrufen.

Der vollständige Widerruf erhält eine eigene, leicht auffindbare Aktion.

Er betrifft sämtliche zuvor erteilten Einwilligungen.

Noch nicht entschiedene neue Verarbeitungszwecke werden dadurch nicht automatisch beantwortet.

Ein Widerruf benötigt keine administrative Genehmigung.

### 17.2 Serverseitige Durchsetzung

Die Erklärung, wirksame Sperre und konkrete Bereinigungsziele werden gemeinsam
gespeichert. Direkt danach folgt der erste Versuch in einer eigenen Transaktion.
Bei PERSONNEL werden die operativen Personaldaten und Zuordnungen entfernt,
bei PHONEBOOK die bestätigten persönlichen Einträge und bei REPORT_RECIPIENT
die Einsatzleitungsberechtigung. PERSONNEL-Ablehnung beendet diese
Berechtigung ebenfalls. Die Datenschutzidentität bleibt für Verwaltung,
Nachweis und erneute Entscheidungen erreichbar. Technische
Berichtsreferenzen behalten erforderliche pseudonyme UUIDs. Die vollständige
PM-09 regelt die dauerhafte Sperrung bereits ausgegebener Berichtszugänge.

### 17.3 Fehlerbehandlung

Offene Vorgänge bleiben auch bei einem späteren Grant gesperrt. Der vorhandene
Wartungsdienst wiederholt fehlgeschlagene Versuche. Die Datenschutzübersicht
und die Datenschutzeinstellungen verlinken **Datenbereinigung nicht
abgeschlossen** mit Identität, Datenbereich und Status. Offene
Identitätskonflikte verhindern irreversible Löschung bis zur autorisierten
Klärung. Die Bereinigung verwendet die ursprünglich gebundenen Datensätze.

### 17.4 Erneute Zustimmung

Eine spätere Zustimmung hebt eine vorherige Ablehnung für den betreffenden Zweck mit Wirkung für die Zukunft auf.

Bereits entfernte operative Daten werden nicht automatisch wiederhergestellt.

Eine erneute administrative Anlage, Übernahme oder Freigabe ist erforderlich.

---

## 18. Zentrale Consent-Prüfung

Es wird ein zentraler serverseitiger Service zur Auswertung der wirksamen Consent-Status eingeführt.

Vorgeschlagene Bezeichnung: `ConsentPolicyService`.

Der Service muss durch sämtliche relevanten fachlichen Verarbeitungspfade verwendet werden.

Insbesondere:

- Manuelle Personalanlage.
- Personaländerungen.
- Personal-CSV-Import.
- Personalübernahme aus dem Portal.
- Telefonbuchanlage und Änderungen einschließlich Telefonbuchimport.
- Telefonbuchübernahme.
- Erstellung von Personal- und Telefonbuch-Source-Snapshots und Publikations-Build.
- Aktivierung neuer Personal- und Telefonbuchpublikationen.
- Berichtsempfängerautorisierung bei Annahme, Linkanforderung, Versand und Portalzugriff.

Für die bestehende aktive Publikation gilt die Auslieferungsausnahme gemäß Abschnitt 19.3. Historische Personal- und Telefonbuchpublikationen werden grundsätzlich nicht reaktiviert; hierfür ist keine historische Consent-Auswertung erforderlich.

Frontend-Filter allein sind nicht ausreichend.

Die Auswertung berücksichtigt:

- Aktuelle Privacy-Identität.
- Aktuellen Consent-Status.
- Betroffenen Data Scope.
- Vorhandene Identitätskonflikte.
- Bestehende fachliche Autorisierungsanforderungen.

Die Department-Einstellung zur Einwilligungserwartung steuert zusätzlich Hinweise und Handlungsbedarf.

---

## 19. Publication-System

### 19.1 Datenquelle und Integrationsgrenzen

Der aktuelle Serverdatenbestand ist die autoritative fachliche Datenquelle. Bestehende verschlüsselte und signierte Publikationen bleiben für die Offline-Nutzung der operativen Personal- und Telefonbuchdaten erforderlich:

- `station_personnel`
- `department_phonebook`
- `station_phonebook`

Einwilligungsstatus, Privacy-UUIDs, Nachweise und Portaladressen werden nicht publiziert. Es gibt keine zusätzliche Consent- oder Berichtsempfängerpublikation. Die operative Empfängeradresse wird im parallelen Arbeitspaket aus dem Tablet-Personaldatensatz entfernt.

Die bestehende Publication-Infrastruktur bleibt erhalten. Bei einer wirksamen Änderung des für ein Dataset relevanten Datenbestands wird der vorhandene Source- und Staging-Workflow (insbesondere `mark_dirty()`, Source Revision, Source Fingerprint und Publication Job) genutzt. Mehrere Änderungen dürfen gemäß bestehender Logik zusammengefasst werden. Es wird keine separate Privacy-Build-Queue eingeführt.

### 19.2 Prüfzeitpunkte und Neuaktivierung

Die gemeinsame operative Consent-Prüfung begrenzt den Source Snapshot beim Start des Builds und die unmittelbar vor der Aktivierung verglichene aktuelle Quelle. Der Build erstellt Zusammenfassung und Artefakt aus demselben eingefrorenen Snapshot. Eine neue Publikation darf keine zum Aktivierungszeitpunkt gesperrte Verarbeitung enthalten.

Zwischen Prüfung und Aktivierung muss eine geeignete transaktionale oder revisionsbasierte Absicherung bestehen. Die bestehende Reihenfolge gilt auch für das Department-Telefonbuch. Auf den Department-Source-Lock folgen Scope, Job und Build-Kandidat. Der finale Vergleich berücksichtigt auch zeitabhängige Änderungen wie abgelaufene Zuweisungen. Verschlüsselung, Signatur und Artefakterstellung erfolgen außerhalb dieser Sperren. Ein vor dem Widerruf erstellter STAGED-, BUILDING- oder READY_FOR_REVIEW-Stand darf nicht nachträglich als bereinigter Stand aktiviert werden, wenn er betroffene Daten noch enthält. In diesem Fall ist ein aktueller, bereinigter Build zu erzeugen.

Eine fehlende digitale Einwilligung allein bleibt kein Blocker. Die bestehende administrative Prüfung und Veröffentlichung bleiben erhalten. Auch leere Personal- oder Telefonbuchpublikationen werden regulär verschlüsselt, signiert und ausgeliefert. Änderungen werden für den bestehenden Build um 00:05 UTC gebündelt. Der sofortige manuelle Build bleibt verfügbar.

### 19.3 Bereits aktive Publikationen – akzeptierte Übergangslimitation

Wird eine Verarbeitung innerhalb einer aktiven Publikation ausdrücklich abgelehnt, wird die betreffende neue Verarbeitung im aktuellen Serverdatenbestand sofort gesperrt. Die bestätigten operativen Datensätze werden bereinigt und die betroffenen Publikationsbereiche für eine Nachfolgepublikation vorgemerkt.

**Bis zur Aktivierung der bereinigten Nachfolgepublikation darf die bereits aktive Publikation weiterhin regulär an berechtigte Tablets ausgeliefert werden, obwohl sie noch widerrufene Daten enthält.** Das betrifft auch die zugehörigen Manifest- und Schlüsselfreigaben innerhalb der bestehenden Autorisierung. Die bisherige Known-Good-Logik bleibt insoweit bestehen. Ein fehlgeschlagener Build oder eine ausstehende administrative Freigabe kann diesen Übergang verlängern.

Diese Ausnahme gilt ausschließlich für die fortgesetzte Auslieferung der bisher aktiven Version. Sie erlaubt weder die Neuaktivierung veralteter Kandidaten noch einen Rollback, noch einen erneuten Berichtsempfang trotz aktuellem `DECLINED`-Status. Nach Aktivierung der bereinigten Nachfolgeversion endet die serverseitige Auslieferung der Vorgängerversion nach den bestehenden Autorisierungsmechanismen; deren weitere Verwendung als aktiver Stand ist unzulässig.

Ausstehende Bereinigungen und erforderliche Freigaben müssen administrativ erkennbar sein. Eine verbindliche maximale Dauer dieses Übergangs wurde nicht festgelegt. Die verbleibende Datenschutz- und Betriebsrisikobewertung sowie ein organisatorischer Freigabeprozess sind erforderlich.

### 19.4 Fail Forward (F-03, Variante C)

Für die drei in Abschnitt 19.1 genannten Dataset-Typen wird das Fail-Forward-Modell verwendet. Historische Versionen werden nicht erneut aktiviert, unabhängig vom jeweiligen Consent-Status und davon, ob sie vor oder nach Einführung des Privacy Management erstellt wurden.

- Explizite Rollback-Aktionen entfallen in UI und Backend für diese Dataset-Typen.
- Die implizite Aktivierung eines Vorgängers beim Löschen einer aktiven Publikation ist ebenfalls zu verhindern.
- Fachliche Fehler werden im aktuellen Serverdatenbestand korrigiert und über eine neue Publikation mit neuer Versionsnummer behoben.
- Der bisherige aktive Datenstand bleibt bei fehlgeschlagenen Builds im Rahmen der bestehenden Autorisierung und der Ausnahme in Abschnitt 19.3 verfügbar.
- Historische verschlüsselte und signierte Publikationsartefakte werden nicht nachträglich verändert.
- Die Rollback-Funktionalität aller übrigen Dataset-Typen bleibt unverändert.

Ein Publication Identity Index und eine historische Consent-Auswertung ausschließlich für Rollback-Zwecke sind nicht erforderlich. Ein bereinigter Rollback auf Basis alter Source Snapshots ist nicht vorgesehen.

### 19.5 Aufbewahrung historischer Publikationsinhalte

Die bestehende Publication Retention wird für die drei personenbezogenen Dataset-Typen an Fail Forward angepasst. Historische Versionen dürfen nicht allein zur Wiederherstellung als Rollback-Vorgänger dauerhaft geschützt werden. Technische Versionshistorie und erforderliche Audit-Nachweise bleiben erhalten, personenbezogene Nutzdaten sollen dagegen zeitnah entfernt werden.

Der vorhandene Mechanismus für terminale Zustände, Grant-Widerruf, Entfernung von Source Snapshots und physische Artefaktbereinigung ist bevorzugt wiederzuverwenden. Bei der Detailkonzeption sind auch fehlgeschlagene, abgebrochene und abgelehnte Build-Kandidaten, noch vorhandene Kopien sowie Wiederholbarkeit bei Bereinigungsfehlern zu berücksichtigen.

Die reguläre Publication Maintenance entfernt abgelöste personenbezogene Artefakte und nicht mehr benötigte Snapshots terminaler Builds ohne zusätzliche Wartezeit und ohne geschützte Rollback-Vorgänger. Versionsidentität, signierte Metadaten und Audit-Nachweise bleiben erhalten. Die Maintenance schützt die aktive Publikation. Für die übrigen Dataset-Typen gelten die bisherigen Retention-Regeln.

---

## 20. FireDash-App und Offline-Lease

### 20.1 Allgemeines

Das Mitgliederportal wird ausschließlich als responsive Webanwendung umgesetzt. Es ist keine zusätzliche Mitglieder-App erforderlich.

Die bestehenden Personal- und Telefonbuchpublikationen, der vorhandene Synchronisationsvertrag und die bestehende Tablet-Autorisierung bleiben grundsätzlich erhalten. App-Änderungen sind nur insoweit erforderlich, wie die zuverlässige Installation bereinigter Datenbestände innerhalb dieses Vertrags oder das parallele Arbeitspaket zur Entfernung der Empfängeradresse dies erfordert.

### 20.2 Lokale Datenbestände

Bei erfolgreicher Installation der bereinigten Nachfolgepublikation müssen aktuelle lokale Personal- und Telefonbuchreferenzdaten entsprechend ersetzt beziehungsweise entfernt werden. Zu berücksichtigen sind insbesondere aktive Datensätze, lokale Caches, Suchindizes, veraltete Publikationsstände und gegebenenfalls personenbezogene lokale Führungsautorisierungsdaten.

Auch eine vollständig leere bereinigte Publikation muss den bisherigen Bestand ersetzen können. Das bloße Fehlen einer Publikation im Manifest wird nicht ohne Prüfung als zuverlässige Löschanweisung vorausgesetzt.

Historische Einsatzdokumentationen sind von aktuellen Referenzdaten zu unterscheiden. Eine allgemeine Löschung historischer Einsatzdokumentationen oder Änderung der lokalen Berichtsaufbewahrung ist nicht Bestandteil dieses PRD.

### 20.3 Offline-Betrieb – akzeptierte technische Limitation (F-01)

Es wird keine zusätzliche Privacy-Lease, keine separate Offline-Gültigkeitsfrist und kein zusätzliches Privacy-Revision- oder Synchronisationsbestätigungsprotokoll eingeführt. Die bestehende Tablet-Offline-Lease bleibt die einzige zeitliche Offline-Autorisierungsgrenze.

Eine sofortige Fernlöschung vollständig offline betriebener Geräte ist nicht möglich. Bereits lokal installierte Daten können bis zur erfolgreichen Installation einer bereinigten Publikation weiterhin verfügbar sein. Solange keine bereinigte Version aktiv ist, kann auch eine erfolgreiche Synchronisation noch den bisherigen Datenstand beziehen (Abschnitt 19.3).

Die bestehende Lease kann vor Abschluss der Datensynchronisation erneuert werden. Bei fehlgeschlagenen oder unvollständigen Synchronisationen kann ein bisheriger Known-Good-Datenbestand deshalb auch über das Ende der ursprünglichen Lease hinaus verfügbar bleiben. Diese technische Limitation wird ausdrücklich akzeptiert; es wird kein zusätzlicher Mechanismus zur sofortigen lokalen Consent-Durchsetzung eingeführt.

Die vorhandenen Regeln bei Ablauf der jeweils gültigen Lease, bei Gerätewiderruf und bei Deprovisionierung bleiben unverändert. Die aktuelle serverseitige Berichtsempfängerautorisierung wird durch eine alte lokale Kopie nicht ersetzt oder aufgehoben.

### 20.4 Datenminimierung

Nicht an Tablets übertragen werden:

- Privacy-UUIDs.
- Einladungsliste.
- Einwilligungsstatus, Einwilligungshistorien und Einwilligungsnachweise.
- Persönliche Portal-E-Mail-Adressen.
- Personenbezogene E-Mail-Adressen aus Telefonbucheinträgen.
- Operative Berichtsempfänger-E-Mail-Adressen im Zielvertrag des parallelen Arbeitspakets.

Operative Person-UUIDs, Anzeigenamen, Führungsberechtigungen und erforderliche Telefonbuchinformationen bleiben Bestandteil ihrer vorhandenen Dataset-Typen, soweit fachlich zulässig. Die genaue Darstellung der Empfängerverfügbarkeit und die Behandlung alter lokaler E-Mail-Kopien sind im parallelen Arbeitspaket zu klären. Es wird keine zusätzliche Empfängerpublikation eingeführt.

---

## 21. Berichtstransfer

Der vorhandene Berichtstransfer behält seine bestehenden fachlichen und technischen Autorisierungsmechanismen.

Die Consent-Prüfung ergänzt insbesondere:

- Empfängerermittlung anhand des aktuellen Serverdatenbestands.
- Annahme empfängerbezogener Übertragungen.
- Erstellung von Berichtslink-Freigaben.
- Versand.
- Portalzugriff.
- Entzug bestehender Zugangsfreigaben.

Eine Zustimmung für `REPORT_RECIPIENT` erteilt keine Führungsberechtigung und keinen eigenständigen Zugriff auf Einsatzberichte.

Bei `UNDECIDED` bleibt das vorhandene Autorisierungsverhalten bestehen.

Bei `DECLINED` wird die betreffende optionale Empfängerverarbeitung unterbunden.

Die individuell zugeordnete dienstliche E-Mail-Adresse ist unabhängig von der Berichtsfunktion (D-19 und D-28). Dieselbe Adresse kann am operativen Personaldatensatz und an der Datenschutzidentität gespeichert sein. Die Zugangs- und Empfängerberechtigungen bleiben getrennt. Der Tablet-Request übermittelt weiterhin die operative Empfänger-Person-UUID; die Adresse wird ausschließlich anhand des aktuellen Serverdatenbestands aufgelöst. Die bestehende fachliche Autorisierung und Domain-Policy gelten zusätzlich zum Consent-Status. Eine alte Tablet-Publikation darf einen aktuellen serverseitigen `DECLINED`-Status nicht umgehen. Die Entfernung des E-Mail-Feldes aus dem Tablet-Datensatz ist eine separat umgesetzte Abhängigkeit (Abschnitt 20.4).

---

## 22. Aufbewahrung und Löschung

### 22.1 Eigenständiger Lebenszyklus

Ablehnung und Widerruf beschränken die betroffene Verarbeitung.
**Endgültiges Ausscheiden** ist die irreversible administrative Schließung der
gesamten Identitätsfamilie. Die Aktion erfordert Department-Administratorrechte,
eine aktuelle Reauthentifizierung und ausdrückliche Bestätigung der konkret
betroffenen Datensätze. Sie entfernt operative Identitätsdaten, Wachzuordnungen
und bestätigte persönliche Telefonbucheinträge, gibt frühere Adressen frei und
entzieht Portalzugänge. Eine spätere Aufnahme erhält neue UUIDs und beginnt
ohne wirksame Zustimmung oder Ablehnung.

### 22.2 Zu unterscheidende Datenkategorien

- Nicht abgeschlossene Einladungen.
- Persönliche Portalidentitäten.
- Aktive Einwilligungsnachweise.
- Historische Einwilligungsnachweise.
- Ablehnungs- und Widerrufsnachweise.
- Identitätszuordnungen.
- Abgelaufene Magic Links und Sessions.
- Operative Personal- und Telefonbuchdaten.
- Historische Personal- und Telefonbuchpublikationen einschließlich Source Snapshots, Artefakten und personenbezogenen Build-Resten (Abschnitt 19.5).

### 22.3 Löschkonzept

D-56 sieht für geschlossene Identitätsfamilien standardmäßig drei
Kalenderjahre ab dem endgültigen Ausscheiden vor. Die Frist gilt pro
Department und wird in UTC berechnet. Änderungen gelten auch für noch
vorhandene geschlossene Familien. Eine Verkürzung erfordert eine ausdrückliche
Bestätigung und eine aktuelle Reauthentifizierung. Der bestehende Wartungsdienst
löscht fällige Familien vollständig einschließlich individueller Nachweise.
Nachweise aktiver Zustimmungen, Ablehnungen und Einschränkungen bleiben
für die laufende Verarbeitung und Durchsetzung erhalten.

D-57 sieht 24 Stunden für nicht mehr nutzbare Privacy-Zugänge und Sitzungen
sowie sieben Tage ab Abschluss für Privacy-Versandversuche vor. Technische
Abhängigkeiten bleiben bis zum Wegfall ihres Zwecks erhalten. Personal- und
Telefonbuchimporte geben personenbezogene Staging-Daten nach erfolgreichem
Abschluss frei. Nicht abgeschlossene Vorschauen behalten ihre bisherige
Sieben-Tage-Frist.

D-58 entfernt nach 90 Tagen nicht mehr erforderliche personenbezogene
Auditdaten. Ereignisart und Zeitpunkt bleiben für die technische
Nachvollziehbarkeit erhalten. Abhängige Sicherheitsnachweise bleiben für
ihren Zweck verfügbar. Die bestehenden Fristen für Berichte und
Replay-Tombstones sowie Fail Forward bleiben gültig.

D-59 bis D-64 sind in PM-12.2 umgesetzt. Stündliche kombinierte
Restic-Sicherungen laufen zur Minute 15 UTC, mit sieben Tagen rollierender
Aufbewahrung und täglicher physischer Bereinigung außerhalb des
Publikationszeitfensters. Bei Sicherungsausfällen bleibt der jüngste
Wiederherstellungspunkt erhalten. Altbestände erfordern nach der Validierung
einer kombinierten Sicherung eine ausdrückliche Freigabe zur Löschung.

`fire-restore` führt durch die isolierte Prüfung, geschützte Übernahme,
Ungültigmachung kurzlebiger Zugänge, Prüfung durch die Administration und
separat bestätigte Freigabe. Die Administration bewertet mögliche Verluste
seit der Sicherung und prüft insbesondere Widerrufe, Offboarding und
Berechtigungen. Das Mitgliederportal bleibt deaktiviert.

D-62 und R-46 begrenzen die Aufbewahrung von Berichtstransfer-Generationen
auf 96 Stunden ab Ausstellung. Die Fristen für Berichtsinhalte (48 Stunden)
und technische Einreichungsnachweise (96 Stunden) bleiben unverändert.
R-47 erhält bei der Audit-Minimierung nach 90 Tagen fest definierte technische
Ergebnisse, Löschgründe und aggregierte Zähler.

---

## 23. Datenmodell und Backend-Struktur

Vorgeschlagene neue Django-App:

`apps/privacy/`

### 23.1 Fachliche Modelle

| Modell | Aufgabe |
|---|---|
| PrivacyPolicy | Department-spezifische Datenschutzkonfiguration |
| PrivacyPortal | Portalkonfiguration |
| PrivacyPortalVersion | Veröffentlichte unveränderbare Formularversion |
| ConsentDefinition | Stabile Einwilligungsdefinition |
| ConsentDefinitionVersion | Versionierter Text, Antworttexte und Scope-Zuordnung |
| PrivacySubject | Dauerhafte Datenschutzidentität |
| PrivacyInvitation | Einladung und Versandstatus |
| PrivacyAccessGrant | Magic-Link-Zugangsfreigabe |
| PrivacyDeclaration | Vollständiger Erklärungsnachweis |
| ConsentEvent | Unveränderbare Entscheidungshistorie |
| EffectiveConsent | Transaktional gepflegte Projektion der wirksamen Entscheidungen |
| IdentityReconciliation | Persistente Zuordnungsvorschläge und Konfliktauflösung |

Zusätzlich sind geeignete persistente Zustände für technische Bereinigungen und deren Wiederholung vorzusehen (fachliche Modellverantwortlichkeit `PrivacyCleanupState`). Die genaue Tabellenaufteilung, einschließlich der Wiederverwendung vorhandener Session- und Maintenance-Mechanismen, bleibt der Detailarchitektur vorbehalten. Kein separates PrivacyEmailBinding, kein PublicationIdentityIndex für historische Rollback-Prüfungen und keine PrivacyRevision.

Ein allgemeines `PrivacyProcessingTask`- oder Ticketmodell ist nicht erforderlich.

Die Modellnamen sind Architekturvorschläge und können an die vorhandenen FireDash-Konventionen angepasst werden.

### 23.2 Integritätsanforderungen

- Eindeutige persönliche Portal-E-Mail je Department.
- Keine departmentübergreifenden Verknüpfungen.
- Höchstens ein aktiver Personaldatensatz je PrivacySubject.
- Mehrere Telefonbucheinträge je PrivacySubject möglich.
- Keine automatische doppelte Personalanlage.
- Nachvollziehbare Identitätskonsolidierung.
- Unveränderbare veröffentlichte Formularversionen.
- Unveränderbare abgegebene Erklärungen.
- Erhalt historischer Referenzen bei Zusammenführungen.
- Idempotente Einladungs-, Import- und Bereinigungsprozesse.
- Transaktionale Absicherung konkurrierender Entscheidungen, Datenfreigaben und neuer Publikationsaktivierungen.
- Atomare Konsistenz zwischen Erklärungsnachweis, ConsentEvent und EffectiveConsent.
- Die bestehende aktive Publikation darf ausschließlich gemäß Abschnitt 19.3 vorübergehend weiter ausgeliefert werden.

Die Eindeutigkeit natürlicher Personen ist durch Matching und administrative Klärung sicherzustellen; sie kann nicht allein über einen Datenbank-Unique-Constraint garantiert werden.

---

## 24. Berechtigungen und Audit

### 24.1 Administrative Berechtigungen

Die bestehende rollen- und scopebasierte Autorisierung wird weiterverwendet.

Department-Administratoren verwalten das Datenschutzmanagement ihres Departments.

Station-Administratoren erhalten ausschließlich ausdrücklich autorisierte, wachbezogene Funktionen.

Aus einer technischen Systemadministratorrolle entsteht keine automatische fachliche Berechtigung zur Einsicht sämtlicher Einwilligungsnachweise.

Mitglieder erhalten ausschließlich Zugriff auf ihre eigene Datenschutzidentität und ihre Nachweise.

### 24.2 Audit

Relevante Ereignisse werden über das vorhandene Audit-System dokumentiert.

Insbesondere:

- Änderung der Department Privacy Policy.
- Veröffentlichung einer Formularversion.
- Änderung der Scope-Zuordnung.
- Aufnahme in die Einladungsliste.
- Versand einer Einladung.
- Abgabe einer Erklärung.
- Zustimmung, Ablehnung und Widerruf.
- Identitätsverknüpfung.
- Konsolidierung.
- Verwerfen eines Zuordnungsvorschlags.
- Administrative Datenübernahme.
- Blockierte Importe.
- Blockierte Publikationen.
- Blockierte Rollback-Versuche beziehungsweise unzulässige Neuaktivierungen der drei Fail-Forward-Dataset-Typen.
- Bereinigung und Löschung.
- Fehlgeschlagene Bereinigungsvorgänge.

Logs enthalten keine vollständigen Magic Links, Tokens oder unnötigen Kopien personenbezogener Erklärungsinhalte.

---

## 25. Abwärtskompatibilität

Die Einführung des Datenschutzmanagements muss für vorhandene FireDash-Installationen ohne Unterbrechung des operativen Betriebs möglich sein.

Anforderungen:

- Bestehende Person- und Telefonbuch-UUIDs bleiben unverändert.
- Keine verpflichtende Migration sämtlicher Personen zu PrivacySubjects.
- Keine verpflichtende Portalnutzung.
- Keine standardmäßig aktivierten Einwilligungserwartungen.
- Keine neuen verpflichtenden E-Mail-Felder.
- Bestehende CSV-Formate bleiben kompatibel.
- Keine generelle Sperrung von Bestandsdaten.
- Keine automatische Erzeugung digitaler Einwilligungen.
- Keine automatische Anlage operativer Datensätze.
- Keine Änderung bestehender Führungsberechtigungen.
- Keine zusätzliche Offline-Lease und keine Privacy Revision.
- Bestehende Retention Policies werden weiterverwendet und für personenbezogene Fail-Forward-Publikationen angepasst.
- Bestehender operativer Offline-Betrieb bleibt einschließlich der akzeptierten Limitationen erhalten.
- Rollbacks personenbezogener Dataset-Typen entfallen; alle anderen Dataset-Typen behalten ihre bisherige Funktion.
- Die Änderung des Tablet-E-Mail-Vertrags wird parallel und separat auf Kompatibilität geprüft.

Fehlende erwartete digitale Einwilligungen erzeugen administrative Hinweise, aber keine automatische Betriebssperre.

---

## 26. Implementierungsreihenfolge

### Phase 0 – Architekturanalyse und Spezifikationspräzisierung

- Lesende Analyse der tatsächlichen Repository-Stände und vorhandener Integrationspunkte.
- Freigegebene Entscheidungen F-01 bis F-06 in PRD 2.1 konsolidieren.
- Offene Detailentscheidungen aus Abschnitt 31 klären und konkrete Arbeitspakete, Modell- und Transaktionsgrenzen festlegen.

### Phase 1 – Grundlagen und Konfiguration

- Datenmodelle.
- Migrationen.
- Administrative Autorisierung.
- Department Privacy Settings.
- Datenschutzeinstellungen als Einstieg für offene Bereinigungsvorgänge und reduzierte Nachweise.
- Consent-Status und Data Scopes einschließlich zentraler Entscheidungsauswertung, unveränderbarer Historie und wirksamer Projektion.
- Portal-Builder.
- Markdown und Dokumentversionierung.

### Phase 2 – Identität und Verwaltungsoberfläche

- PrivacySubject.
- Identity Reconciliation Service.
- Konsolidierte Datenschutzübersicht.
- Filter und Detailansichten.
- Konsolidierungsdialog.
- Department Overview und Attention Grabber.
- Bestandsabgleich.

### Phase 3 – Einladung und Mitgliederportal

- Einzeleingabe und CSV-Import.
- Auswahl bestehender Personal- und Telefonbuchdatensätze.
- Einladungsversand.
- Magic Links.
- Mitgliederformular.
- Nachweisführung.
- Bestätigungsmails.
- Änderungen und Widerrufe.

### Phase 4 – Operative Integration

- Personal-Korrektur- und Übernahmeformular.
- Telefonbuchsuche.
- Optionales Telefonbuch-E-Mail-Feld.
- Zentrale Consent-Prüfung.
- Integration manueller Anlage und CSV-Importe.
- Berichtstransfer.

### Phase 5 – Privacy Enforcement

- Publikationsprüfungen und Absicherung konkurrierender Neuaktivierungen.
- Fail Forward für die drei Personal- und Telefonbuch-Dataset-Typen einschließlich Ausschluss impliziter Rollbacks.
- Bereinigungsmechanismen, angepasste Publication Retention, Maintenance und Fehlerbehandlung.
- Verifikation der bestehenden App-Synchronisation einschließlich vollständig leerer Nachfolgepublikationen.
- Dokumentation der akzeptierten Offline- und Auslieferungslimitationen; keine neue Lease oder Privacy Revision.

Die Phasen beschreiben eine Implementierungsreihenfolge und keine voneinander unabhängigen produktiven Freigaben.

Der produktive Betrieb mit echten Einwilligungen setzt eine funktionsfähige serverseitige Widerrufsdurchsetzung, bereinigtes Staging und Veröffentlichung, die separat abgenommene Abhängigkeit zur Entfernung der Empfänger-E-Mail-Adresse sowie die organisatorische Freigabe der ausdrücklich akzeptierten technischen Limitationen voraus.

---

## 27. Akzeptanzkriterien

### 27.1 UI und Konfiguration

- Das Datenschutzmenü besitzt ausschließlich die Ansichten Übersicht und Portal-Builder.
- Datenschutzbezogene Einstellungen sind über eine separate Seite der Department System Settings erreichbar.
- Das endgültige Ausscheiden erfordert keine operative Aufbewahrungsfrist. Geschlossene Identitäten und offene Bereinigungen sind über die Datenschutzeinstellungen erreichbar.
- Einwilligungserwartungen sind separat für alle drei Data Scopes konfigurierbar.
- Die Oberfläche entspricht dem vorhandenen FireDash UI Styleguide.
- Attention Grabber verlinken direkt auf gefilterte Arbeitsansichten.

### 27.2 Portal-Builder

- Individuelle Anzahl und Reihenfolge der Einwilligungsblöcke.
- Markdown-Unterstützung mit sicherer Vorschau.
- Konfigurierbare Accept- und Decline-Texte.
- Technische Scope-Zuordnung je Block.
- Keine widersprüchliche Mehrfachzuordnung eines Scopes innerhalb einer Formularversion.
- Unveränderbare veröffentlichte Versionen.
- Exakte historische Dokumentendownloads.
- Erweiterte Scopes erhalten keine automatische Zustimmung.
- Neue Versionen löschen keine vorhandenen Ablehnungen.
- Redaktionelle und wesentliche Zweckänderungen werden nachvollziehbar unterschieden; scopelose Zwecke bleiben entscheid- und widerrufbar.

### 27.3 Einladungen und Authentifizierung

- Einladungslisten unterstützen Einzeleingabe, CSV, Personal und Telefonbuch.
- Bestehende Datensätze werden direkt mit ihrer Datenschutzidentität verknüpft.
- Wachen können optional vorbelegt werden.
- Fehlende E-Mail-Adressen können ergänzt werden.
- Wiederholte Importe erzeugen keine doppelten Einladungen.
- Einladungsmails enthalten ausschließlich die allgemeine Portaladresse.
- Magic Links werden selbstständig angefordert.
- Magic Links sind einmalig und zeitlich begrenzt.
- Mail-Sicherheitsscanner verbrauchen keine Links.
- Keine Benutzerkonten für Mitglieder.
- Keine Einsicht fremder Datenschutzidentitäten innerhalb der von FireDash bekannten Zuordnungen und Autorisierungen.
- Die aktuelle Portaladresse ist direkt am PrivacySubject gespeichert; bekannte Adressänderungen entziehen bisherige Grants und Sessions.
- Bekannte Neuvergabe überträgt keine früheren Nachweise. Die nicht erkennbare externe Neuvergabe ist als technische Limitation dokumentiert.

### 27.4 Formular und Nachweise

- Vorname und Nachname werden getrennt erfasst.
- Die persönliche E-Mail-Adresse stammt aus der authentifizierten Session.
- Jeder Einwilligungsblock muss ausdrücklich beantwortet werden.
- Vollständige Ablehnung ist möglich.
- UNDECIDED erscheint nicht als Formularantwort.
- Abgegebene Erklärungen enthalten den exakten historischen Wortlaut einschließlich Antworttexten.
- Bestätigungsmails enthalten Widerrufshinweise.
- Mailversandfehler führen nicht zum Verlust einer Erklärung.
- Historische Nachweise können nicht nachträglich verändert werden.
- Erklärungsnachweis, ConsentEvent und EffectiveConsent bleiben auch bei konkurrierenden Entscheidungen transaktional konsistent.

### 27.5 Bestandsabgleich und Konsolidierung

- Vorhandene operative Datensätze ohne PrivacySubject werden in der relevanten Datenschutzübersicht berücksichtigt.
- Fehlende erwartete Einwilligungen werden als Handlungsbedarf angezeigt.
- Einwilligungen ohne operative Datensätze sind sichtbar.
- Eindeutige, vertrauenswürdige E-Mail-Treffer werden automatisch verknüpft.
- Identische Namen und Wachen erzeugen administrative Zuordnungsvorschläge.
- Mehrdeutige Treffer werden nicht automatisch zusammengeführt.
- Ungeklärte Fälle bleiben persistent sichtbar.
- Eine manuelle Konsolidierung ohne automatischen Treffer ist möglich.
- Doppelte PrivacySubjects können kontrolliert konsolidiert werden.
- Historische Nachweise bleiben unverändert.
- Bestehende Führungsberechtigungen und operative UUIDs bleiben erhalten.
- Vorsorgliche Einwilligungen ohne fachlichen Bedarf erzeugen keine dauerhaften Fehlermeldungen.

### 27.6 Operative Datenübernahme

- Nur Personen mit passendem GRANTED-Scope können aus dem Portal übernommen werden.
- Personalübernahme bietet ein Korrektur- und Ergänzungsformular.
- Führungsberechtigungen sind bei der Personalübernahme administrativ einstellbar.
- Anzeigenamen werden automatisch generiert.
- Telefonbucheinträge unterstützen optionale personenbezogene E-Mail-Adressen.
- Telefonbuchanlage bietet eine Suche nach Personen mit passender Zustimmung.
- Bereits vorhandene Personaldatensätze werden nicht doppelt angelegt.
- Einwilligungen allein lösen keine operative Datenanlage aus.

### 27.7 Status und Abwärtskompatibilität

- UNDECIDED ohne Einwilligungserwartung bleibt vollständig neutral.
- UNDECIDED mit Einwilligungserwartung erzeugt Hinweise, aber keine automatische Sperrung.
- DECLINED blockiert neue betroffene optionale Verarbeitungen im aktuellen Serverdatenbestand; die eng begrenzte Ausnahme für bereits aktive Publikationen und bestehende lokale Kopien ist in Abschnitten 19 und 20 definiert.
- Ablehnungen können nicht durch erneute Anlage, Import oder Entfernen einer Verknüpfung umgangen werden.
- Bestehende Installationen können das Feature nachträglich aktivieren.

### 27.8 Widerruf und Publikation

- Einzelne oder sämtliche erteilten Einwilligungen können selbstständig widerrufen werden.
- Widerrufe werden unmittelbar im aktuellen Serverdatenbestand wirksam; technische Bereinigung kann nachgelagert erfolgen und Fehler heben die Sperrung nicht auf.
- Die Bereinigung markiert die betroffenen Publikationsbereiche im bestehenden Workflow. Administrativer Handlungsbedarf und Fehler sind sichtbar. Die vollständige Nachfolgedurchsetzung bleibt PM-10.
- Neue Publikationen enthalten keine ausdrücklich abgelehnte Verarbeitung. Gleichzeitiger Widerruf und Publikationsaktivierung sowie ältere STAGED-, BUILDING- und READY_FOR_REVIEW-Kandidaten sind sicher abgesichert.
- Die bisher aktive Version darf bis zur Aktivierung der bereinigten Nachfolgeversion weiterhin ausgeliefert werden. Nach dem Wechsel ist eine erneute reguläre Auslieferung oder Reaktivierung der Vorgängerversion ausgeschlossen.
- Explizite und implizite Rollbacks für `station_personnel`, `department_phonebook` und `station_phonebook` sind serverseitig ausgeschlossen; andere Dataset-Typen bleiben unverändert.
- Ein fehlerhafter Build zerstört den bisher aktiven Datenstand nicht. Korrekturen erfolgen über Fail Forward aus dem aktuellen Serverdatenbestand.
- Fehlgeschlagene Bereinigungen bleiben sichtbar und wiederholbar.
- Berichtstransfer berücksichtigt jederzeit den aktuellen Scope-Status und die fachliche Autorisierung; alte Tablet-Daten können eine Ablehnung nicht umgehen.
- Erfolgreiche Installation einer bereinigten Nachfolgepublikation ersetzt die betroffenen lokalen Referenzdaten einschließlich leerer Datasets.
- Die bestehende Offline-Lease bleibt die einzige zeitliche Offline-Autorisierungsgrenze; keine zusätzliche Privacy Revision oder Lease.
- Fortgesetzte Auslieferung der aktiven Vorgängerversion, Offline-Betrieb und Lease-Erneuerung vor erfolgreicher Datensynchronisation sind als akzeptierte technische Limitationen dokumentiert und im End-to-End-Test nachvollziehbar.
- Es werden keine Datenschutzidentitäten, Consent-Informationen oder Nachweise publiziert. Der Zielvertrag ohne Empfänger-E-Mail-Adresse wird im parallelen Arbeitspaket gesondert abgenommen.

### 27.9 Aufbewahrung

- Datenschutzidentitäten und operative Daten besitzen getrennte Lebenszyklen.
- Vollständige Ablehnungen führen nicht zum unbeabsichtigten Verlust weiterhin erforderlicher Nachweise.
- Aufbewahrungs- und Löschregeln sind dokumentierbar beziehungsweise konfigurierbar.
- Nicht mehr erforderliche personenbezogene Nachweise können fristgerecht gelöscht werden.
- Historische personenbezogene Publikationsinhalte werden entsprechend der noch festzulegenden Retention-Regel bereinigt; keine Aufbewahrung allein als Rollback-Vorgänger.
- Die aktive Publikation und technische Versionshistorie werden durch Retention nicht unbeabsichtigt entfernt.

---

## 28. Definition of Done

- Vollständige Implementierung der definierten Funktionen.
- Verlustfreie Datenbankmigrationen.
- Einhaltung des bestehenden UI Styleguides.
- Wiederverwendung vorhandener Sicherheits- und Autorisierungsmechanismen.
- Automatisierte Unit-, Integrations-, Autorisierungs- und Regressionstests.
- Tests für Identitätskonflikte und doppelte Datensätze.
- Tests für konkurrierende Entscheidungen, Importe und Publikationsvorgänge.
- Tests für Fail Forward, explizite und implizite Rollback-Sperren, ältere Build-Kandidaten und Publication Retention; Regressionstests für unveränderte Rollbacks anderer Dataset-Typen.
- Tests der ausdrücklich erlaubten Übergangsauslieferung bis zum Wechsel auf die bereinigte Version sowie der aktuellen Berichtsempfängerautorisierung während dieser Übergangszeit.
- Tests für Portal-Deaktivierung und E-Mail-Änderungen.
- Erfolgreicher End-to-End-Test eines bestehenden Feuerwehrdatenbestands.
- Erfolgreicher End-to-End-Test eines erstmaligen Mitglieder-Onboardings.
- Erfolgreicher Widerrufstest einschließlich serverseitiger Sperrung, bereinigtem Staging, administrativer Veröffentlichung und regulärer Tablet-Synchronisation (auch bei leerem Dataset).
- Nachweis der separat implementierten und abgenommenen Entfernung der Berichtsempfängeradresse aus dem Tablet-Datensatz; keine doppelte Implementierung in diesem Projekt.
- Dokumentation und praktische Verifikation der akzeptierten technischen Limitationen F-01, F-03 und F-04.
- Aktualisierung der technischen und administrativen Dokumentation.
- Dokumentation des Datenschutzidentitäts-Lebenszyklus.
- Dokumentation der Aufbewahrungs- und Löschregeln.
- Organisatorische und datenschutzrechtliche Bewertung und Freigabe der vorgesehenen Datenverarbeitungen einschließlich der akzeptierten Limitationen vor produktiver Einführung.
- Alle für die Implementierung beziehungsweise produktive Freigabe relevanten offenen Entscheidungen aus Abschnitt 31 sind geklärt; keine ungeprüfte Behauptung vollständiger DSGVO-Konformität.

---

## 29. Referenzimplementierungen

Bei der Umsetzung sind insbesondere folgende vorhandene Komponenten zu berücksichtigen:

- `docs/FireDash_UI_Styleguide.md`
- `templates/portal/department_settings.html`
- `templates/portal/department_outbound_email.html`
- `apps/portal/overview.py`
- `apps/portal/legal_views.py`
- `apps/organizations/legal_services.py`
- `apps/personnel/models.py`
- `apps/personnel/forms.py`
- `apps/personnel/services.py`
- `apps/reference_data/models.py`
- `apps/publications/builders.py`
- `apps/publications/registry.py`
- `apps/publications/models.py`
- `apps/publications/services.py`
- `apps/publications/manifests.py`
- `apps/publications/restore.py`
- `apps/publications/retention.py`
- `apps/file_library/locking.py`
- `apps/ingestion/services.py`
- `apps/reference_data/services.py`
- `apps/tablets/services.py`
- `apps/outbound_mail/recipients.py`
- `apps/report_transfer/`
- `docs/report-transfer.md`
- `docs/tablet-api.md`

App-Referenzen für die bestehende Synchronisation und Datenhaltung:

- `Services/FireDashProvisioningService.swift`
- `Services/FireDashPersonnelDatasetStore.swift`
- `Services/FireDashPersonnelDatasetSynchronizer.swift`
- `Services/FireDashPhoneBookDatasetStore.swift`
- `Services/FireDashPhoneBookDatasetSynchronizer.swift`
- `Services/FireDashReportDeliveryHistoryStore.swift` (paralleles E-Mail-Arbeitspaket)

Analysierte Repository-Baselines: Server `4e426735f2e10f9a71ab974ebd1614352bb31839`, App `51657119d944a8953c819980e9a798ee3eb67947`. Diese HEADs wurden in PM-00 lesend verifiziert. Die Referenzen sind vor Implementierungsbeginn gegen den dann aktuellen Repository-Stand zu prüfen. Die Auflistung bedeutet keine abgeschlossene Detailprüfung sämtlicher Pfade.

---

## 30. Architekturleitlinie

Das FireDash Privacy Management verbindet ein individuell konfigurierbares Datenschutzportal mit dem tatsächlichen operativen Datenbestand einer Feuerwehr.

Die Lösung ist optional nutzbar, mandantenfähig und abwärtskompatibel.

Der Schwerpunkt liegt nicht allein auf der Einholung von Einwilligungen, sondern auf deren eindeutiger Zuordnung, nachvollziehbarer Dokumentation und zuverlässiger technischer Berücksichtigung.

**Explizite Zustimmung ermöglicht die Datenübernahme.**

**Explizite Ablehnung verhindert neue betroffene optionale Verarbeitungen im aktuellen Serverdatenbestand.** Die bisher aktive Personal- oder Telefonbuchpublikation darf bis zur Aktivierung ihrer bereinigten Nachfolgeversion weiterhin ausgeliefert werden; lokale Bestände unterliegen der bestehenden Offline- und Synchronisationslogik.

**Fehlende digitale Einwilligung bleibt operativ neutral und erzeugt nur bei entsprechender Department-Policy einen Handlungsbedarf.**

**Zusammengehörige Datenbestände müssen erkannt, konsolidiert und dauerhaft verknüpft werden.**

**Personenbezogene Personal- und Telefonbuchpublikationen folgen Fail Forward aus dem aktuellen Serverdatenbestand; historische Versionen werden nicht erneut aktiviert.**

---

## 31. Freigegebene Architekturentscheidungen und offene Detailfragen

### 31.1 Entscheidungsregister (12.12.2026)

Die [freigegebenen Entscheidungen D-20 bis D-27](privacy-consent-domain.md#pm-07-member-declarations-and-evidence)
haben in den Abschnitten 6, 12–14 und 17 Vorrang vor abweichenden Angaben.

Die [freigegebenen Entscheidungen D-19, D-28, D-29 und D-35](privacy-consent-domain.md#pm-081-official-email-import-identity-and-tablet-data-minimization)
regeln die allgemeine dienstliche Personaladresse, die davon unabhängige
Empfängerberechtigung, die optionale Personalnummer mit identitätsorientiertem
CSV-Abgleich und den Personal-Tablet-Datensatz ohne E-Mail-Adressen.

| Finding | Freigegebene Entscheidung | Maßgebliche Abschnitte |
|---|---|---|
| F-01 | Bestehende Offline-Lease und Known-Good-Synchronisation unverändert; technische Limitation akzeptiert; bereinigte Publikation bei erforderlicher Datenbereinigung stagen | 17, 19, 20 |
| F-02 | Bestehende operative Publikationen erhalten; keine neuen Privacy- oder Empfängerpublikationen; Empfängeradresse parallel aus Tablet-Personaldatensatz entfernen | 5, 19, 20, 21 |
| F-03 | Variante C (Fail Forward) für Personal- und Telefonbuchpublikationen; bisher aktive Version bleibt bis zur bereinigten Nachfolgeversion auslieferbar | 19, 22 |
| F-04 | Variante A: eine aktuelle Portal-E-Mail direkt im PrivacySubject; Administrator verantwortet Zuordnung; nicht erkennbare externe Neuvergabe akzeptiert | 7, 12 |
| F-05 | Versionierte Zwecke, unveränderbare Historie und transaktional gepflegter wirksamer Consent-Status | 5, 6, 23 |
| F-06 | Unmittelbar wirksame serverseitige Sperrung getrennt von nachgelagerter, wiederholbarer technischer Bereinigung | 17, 22 |

### 31.2 Noch nicht verbindlich entschiedene Details

| Thema | Offene Entscheidung bzw. Nachweis |
|---|---|
| Publication Retention | Fail Forward entfernt abgelöste personenbezogene Inhalte und entbehrliche terminale Build-Reste in der regulären Maintenance. Wiederholungen, Intervalle und technische Restmetadaten in Alpha prüfen. |
| Dauer der Übergangsauslieferung | Keine zusätzliche technische Sperrfrist beschlossen. Organisatorische Zuständigkeit, zeitnahe Bearbeitung und Freigabe sowie Risikobewertung festlegen. |
| Aufbewahrung von Privacy-Daten | Produktfristen gemäß D-56 bis D-58 sind umgesetzt. Betreiber prüfen Rechtsgrundlagen und externe Aufbewahrung. D-59 bis D-64 sind in PM-12.2 umgesetzt. |
| Consent, Rollen und Veröffentlichung | Implementierte Projektionen, Identitätskonflikte, Autorisierungsgrenzen, Nachweiszugriffe und Fail Forward sind im [Domänenvertrag](privacy-consent-domain.md) beschrieben. Praktische Alpha-Abnahme bleibt offen. |
| Portal und Outbound Mail | Browser- und tatsächliche Mailzustellung nur in einer isolierten Abnahmeumgebung prüfen. Die produktive Aktivierung bleibt separat freigabepflichtig. |
| Tablet-Synchronisation | Installation leerer Nachfolgepublikationen und tatsächliche Bereinigung von Referenzdaten und Caches prüfen; keine zusätzliche Privacy-Revision einführen. |
| Paralleler E-Mail-Vertrag | Sämtliche App-Verwendungen der Empfängeradresse, Anzeige der Empfängerverfügbarkeit, alte lokale Kopien und API-Kompatibilität im separaten Arbeitspaket klären. |

Diese Liste stellt keine Erweiterung des Projektumfangs dar. Sie verhindert, dass noch nicht entschiedene Fristen, Modellnamen oder technische Details als freigegeben behandelt werden. Die freigegebenen Architekturentscheidungen bleiben maßgeblich; Änderungen bedürfen einer erneuten fachlichen Entscheidung.

### Freigegebene Präzisierung für PM-08.2

Die Vorgaben zu D-28, D-32, D-33, D-34, D-36, D-37 und D-40 in
[Operational consent and identity](privacy-consent-domain.md#pm-082-operational-consent-and-identity)
präzisieren die Abschnitte 3, 5, 6, 9, 10 und 15–19. Insbesondere bleibt eine
fehlende Entscheidung für reguläre Verarbeitung zulässig. Die Berichtsfunktion
setzt zulässige Personalverarbeitung voraus. Nach einer Ablehnung oder einem
Widerruf der Personalverarbeitung sind eine erneute ausdrückliche
Berichtseinwilligung und eine bewusste administrative Zuweisung nötig. Die
deaktivierte Portaloberfläche hebt bestehende Beschränkungen nicht auf.
R-34 und R-35 berücksichtigen das aktuelle Personalschema bei Neubau und
Aktivierung. Allgemeine Bereinigung und Fail Forward bleiben den späteren
Paketen vorbehalten.


### Freigegebene Präzisierung für PM-08.3

[D-30, D-31, D-38, D-39, D-41 bis D-50 und R-37](privacy-consent-domain.md#pm-083-offboarding-refusal-cleanup-and-reduced-evidence)
haben Vorrang für die Abschnitte 4, 7, 9, 14–17, 19, 21–24 und 26–27. Der operative
Wartungsdienst bereinigt nach einer wirksamen Ablehnung oder einem Widerruf.
Das endgültige Ausscheiden erzeugt keine Einwilligungsereignisse. R-37
berücksichtigt auch persistierte ungeklärte Identitätsbeziehungen ohne
gegenwärtigen Namens- oder Adresstreffer. D-42 und D-43 beschreiben die weitere
Nachweislöschung und Backup-Strategie für PM-12.


### Freigegebene Präzisierung für PM-09

[D-51, D-52 und D-53](privacy-consent-domain.md#pm-09-report-access-revocation-and-processing-boundaries)
präzisieren die Zugriffsprüfung, die dauerhafte Sperrung von Berichtszugängen
und die Transaktionsgrenzen. Die Datenschutzübersicht und der Berichtsversand
verwenden dieselben Regeln zur Empfängerberechtigung. Maßgebliche Ablehnungen,
Adress- und Berechtigungsänderungen sperren die betroffenen Zugangsgenerationen
dauerhaft. Eine spätere Wiederfreigabe erfordert einen neuen Zugang. Bereits
autorisierte Antworten und Versandvorgänge können noch enden. Bei Downloads
gilt die bekannte Inhaltsfrist weiter. Berichtsaufbewahrung und technischer
Wiederholungsvertrag bleiben bestehen.


### PM-10 — Durchsetzung und Fail Forward

Die Veröffentlichung berücksichtigt wirksamen Consent, ungeklärte
Identitätsbeziehungen und ausstehende Bereinigung bereits vor der physischen
Datenlöschung. Eine alleinige Ablehnung von `REPORT_RECIPIENT` unterdrückt die
Führungskräfteeignung im Personal-Dataset. Die zulässigen übrigen Personaldaten
bleiben enthalten. Eine verzögerte Bereinigung kann die Sperre nicht aufheben.

Die bestehenden Build-, Manifest-, Download- und Schlüsselfreigabedienste setzen
Abschnitt 19 durch. Die Architekturentscheidungen D-51 bis D-53 und das kürzere
Sperrfenster für administrative Nachweise (R-42) sind in der
[Domänendokumentation](privacy-consent-domain.md#pm-10-consent-compliant-publications-and-fail-forward)
beschrieben. Die praktische Prüfung der Tablet-Ablösung und Offline-Nutzung
setzt die kompatible Swift-Version voraus.


### PM-11 — Digitale Berichtsempfangsberechtigung und Tablet-Kompatibilität

Nach D-55 bezeichnet `incident_commander_eligible` im Personal-Dataset die
digitale Berichtsempfangsberechtigung zum Zeitpunkt des Snapshots. Die
dienstliche E-Mail-Adresse muss gültig und nach der Empfängerdomänenregel
zulässig sein. E-Mail- und Domänenbeschränkungen ändern das administrative
Merkmal nicht. Zulässig verarbeitbare Personaldaten bleiben im Dataset.
Die Berichtsverarbeitung prüft die aktuelle Berechtigung weiterhin serverseitig.

R-43 nutzt bei der Manifest-Erstellung die bereits autorisierte Auswahl für
die Schlüsselfreigaben. D-54 sieht gezielte lokale Regressions- und
Integrationstests sowie die vollständige Prüfung im gehosteten CI vor.
Die kompatible App muss vor dem Server-Release auf den betroffenen Tablets
installiert sein. Siehe [Domänenregeln](privacy-consent-domain.md#pm-11-digital-report-recipient-eligibility-and-tablet-compatibility)
und [Tablet-Vertrag](tablet-api.md#station_personnel-artifact_format-json).


### PM-13 — Integration und Wiederanlaufprüfung

R-48 verwendet für den exakt neu erstellten Rollback-Punkt dieselbe isolierte
Datei-, Datenbank-, Berechtigungs- und Schlüsselprüfung wie für den ausgewählten
Wiederherstellungspunkt. Ohne validierten Rollback ist eine gesonderte
Bestätigung erforderlich. R-49 prüft die tatsächliche Anwendung am privaten
Socket unter ihren regulären Dienstberechtigungen. Die gesonderte öffentliche
Freigabe erfordert erfolgreiche HTTPS-Prüfungen und aktive erforderliche
Dienste und Timer. Bei einem Fehler bleibt die Wiederherstellung in Wartung.
R-50 führt durch die Prüfung wiederhergestellter Administratorrollen und
Tablet-Zugänge. Bestätigte Entzüge nutzen die bestehenden,
mandantengebundenen Berechtigungsdienste.

Die Freigabe des Mitgliederportals erfordert eine abgenommene PM-13-Quellprüfung,
vollständiges erfolgreiches gehostetes CI, Abnahme der kompatiblen Swift-App,
integrierte praktische Alpha-Abnahme, organisatorische Bereitschaft und die
ausdrückliche Freigabe durch den Product Owner. Datenbank, Dienst, POST-Handler
und Verwaltungsoberfläche sperren die Aktivierung weiterhin. Siehe die
[praktische Abnahmeliste](acceptance.md#integrated-privacy-management-alpha-acceptance).
