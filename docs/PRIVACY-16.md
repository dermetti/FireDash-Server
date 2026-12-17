# PRD – PRIVACY-16: Datenschutzverwaltung und Mitgliederportal

| Merkmal | Festlegung |
|---|---|
| Projekt | FireDash-Server |
| Version | 1.0 |
| Datum | 18. Dezember 2026 |
| Status | Produktanforderungen |
| Referenzstand | eef957cdf0d68f131db53b90729c8f92532479b8 |
| Zielgruppen | Abteilungsadministratoren und Mitglieder |
| Umsetzung | Vier Implementierungspakete und eine integrierte Abnahme |

---

# 1. Zielsetzung

Die Datenschutzverwaltung und das Mitgliederportal werden grundlegend
hinsichtlich Benutzerführung, Übersichtlichkeit und Bedienbarkeit überarbeitet.

Abteilungsadministratoren sollen Einladungen aus verschiedenen Datenquellen
vorbereiten, unklare Personenzuordnungen prüfen, Datenbestände konsolidieren
und den Stand der Einwilligungen nachvollziehen können.

Mitglieder sollen ihre gültigen Entscheidungen auch auf Smartphones
übersichtlich einsehen, einzelne Verarbeitungszwecke nachlesen und ihre
Entscheidungen ändern oder widerrufen können.

Die bestehende Fachlogik, Datenschutzarchitektur und Nachweisführung
bilden weiterhin die Grundlage.

## 1.1 Wesentliche Projektziele

- Klare Trennung der administrativen Arbeitsabläufe.
- Einheitliche Navigation innerhalb der Datenschutzverwaltung.
- Zentrale Vorbereitung und Prüfung von Einladungen.
- Reduzierung redundanter Bestätigungen.
- Verbesserte Zusammenführung und Zuordnung vorhandener Datenbestände.
- Verständliche Darstellung von Einwilligungen und Ablehnungen.
- Deutlich reduzierter Scrollaufwand im Mitgliederportal.
- Verbesserte mobile Bedienbarkeit.
- Maximale Wiederverwendung bestehender Komponenten.
- Geringer Implementierungs-, Wartungs- und Ressourcenaufwand.

## 1.2 Erfolgskriterien

Der Refactor ist erfolgreich, wenn ein Administrator eine gemischte
Empfängerliste zusammenstellen und korrigieren kann, ohne dabei bereits
Zugänge freizuschalten, und die Adresszuordnung erst beim Versand
einmalig bestätigt.

Ein Mitglied muss seinen aktuellen Entscheidungsstand und die Möglichkeit
zum Widerruf erkennen können, ohne sämtliche Einwilligungstexte
durchscrollen zu müssen.

---

# 2. Architekturprinzipien

Die bestehenden fachlichen Regeln aus `docs/privacy-consent-domain.md`
gelten weiterhin.

Maßgeblich für die Gestaltung ist `docs/FireDash_UI_Styleguide.md`.

Dieses PRD ändert den Zeitpunkt der Aufnahme im Einladungsablauf,
die Navigation, die Darstellung und das Downloadangebot für Mitglieder.

## 2.1 Technische Grundsätze

- Django Templates für serverseitiges Rendering.
- Bootstrap für Layout, Tabellen, Formulare und Komponenten.
- HTMX für dynamische Aktualisierungen.
- Alpine.js bei Bedarf für lokalen Interaktionszustand.
- Native HTML-Elemente bevorzugen.
- Bestehende Autorisierungs- und Audit-Infrastruktur verwenden.
- Bestehende Identitäts- und Einwilligungsservices wiederverwenden.
- Bestehende Datenbanktransaktionen und Sperrmechanismen erhalten.
- Keine zusätzlichen externen Dienste.
- Keine zusätzlichen Frameworks.
- Keine unnötigen Datenbankmodelle.
- Keine parallele Implementierung bestehender Fachlogik.

Die einfachste sichere, robuste und ressourcenschonende Implementierung
ist zu bevorzugen.

## 2.2 Unveränderte fachliche Grundlagen

Folgende Bestandteile bleiben unverändert:

- Einwilligungsmodell.
- Ablehnungs- und Widerrufslogik.
- Historische Nachweisführung.
- Unveränderlichkeit veröffentlichter Formularversionen.
- Kryptografische Integritätsprüfungen.
- Aufbewahrungs- und Löschregeln.
- Mandantentrennung.
- Rollen- und Berechtigungsmodell.
- Bestehende MFA-Anforderungen.
- Magic-Link-Authentifizierung.
- Bestehende Regeln für Personen ohne Entscheidung.
- Bestehende Regeln zur Tablet-Publikation.
- Bestehende Abhängigkeiten zwischen Personalverwaltung und Berichtsempfang.
- Backup- und Wiederherstellungsarchitektur.

---

# 3. Informationsarchitektur und Navigation

## 3.1 Hauptnavigation

Die bisherige Datenschutzübersicht wird in Datenschutzverwaltung umbenannt.

Die Datenschutzverwaltung wird als eigenständiger Navigationspunkt
unter Administration integriert.

    Administration
    ├── Administrator Accounts
    ├── System Settings
    ├── Datenschutzverwaltung
    │   ├── Einladungen
    │   ├── Datenabgleich
    │   └── Personen & Einwilligungen
    ├── Feedback / Tickets
    ├── Audit Logs
    └── Legal

Die Unterpunkte erscheinen bei geöffnetem Datenschutzmodul in der
Desktop- und Mobilnavigation.

Die Navigation muss den aktiven Bereich eindeutig kennzeichnen.

## 3.2 Horizontale Unternavigation

Innerhalb der Datenschutzverwaltung wird eine horizontale
Unternavigation eingeführt.

Diese stellt eine bewusste Ausnahme vom allgemeinen Navigationskonzept dar.

    Datenschutzverwaltung                       Portal aktiviert
    Feuerwehr Hamburg

    Einladungen    Datenabgleich    Personen & Einwilligungen
    ──────────────────────────────────────────────────────────

Die Navigation ist auf allen drei Hauptseiten und den zugehörigen
Unterseiten konsistent dargestellt.

| Reihenfolge | Unterpunkt | Hauptaufgabe |
|---|---|---|
| 1 | Einladungen | Empfänger vorbereiten und Versand bestätigen |
| 2 | Datenabgleich | Verknüpfungen, Konflikte und Duplikate bearbeiten |
| 3 | Personen & Einwilligungen | Versandstand, Entscheidungen und offene Aufgaben prüfen |

Beim Öffnen der Datenschutzverwaltung erscheint standardmäßig
„Personen & Einwilligungen“.

Jede Hauptansicht erhält eine eigene direkt aufrufbare URL.

Die bisherige URL der Datenschutzübersicht soll für die neue
Personenübersicht erhalten bleiben.

Bestehende Verlinkungen aus Dashboard, Detailseiten und
Systemeinstellungen müssen weiterhin funktionieren.

## 3.3 Gemeinsamer Seitenkopf

Alle administrativen Hauptansichten verwenden einen gemeinsamen Seitenkopf.

Enthalten sind:

- Departmentname entsprechend bestehendem Styleguide.
- Seitentitel Datenschutzverwaltung.
- Aktivierungsstatus des Datenschutzportals.
- Verlinkung zu den Datenschutzeinstellungen.
- Horizontale Unternavigation.

Die folgenden Funktionen verbleiben ausschließlich unter System Settings:

- Portalaktivierung und Deaktivierung.
- Portalkonfiguration.
- Formularbuilder.
- Einwilligungserwartungen.
- Aufbewahrungseinstellungen.
- E-Mail-Konfiguration.

Es wird keine zusätzliche Datenschutz-Dashboard-Seite eingeführt.

## 3.4 Berechtigungen

Die Datenschutzverwaltung steht ausschließlich berechtigten aktiven
Department-Administratoren der jeweiligen Abteilung zur Verfügung.

Die bestehenden Ausschlüsse bleiben erhalten.

- Keine abteilungsübergreifenden Zugriffe.
- Kein Zugriff für Stationsadministratoren.
- Kein regulärer Zugriff für Systemadministratoren.
- Keine Erweiterung bestehender Sonderberechtigungen.

Alle vollständigen Seiten, HTMX-Fragmente, Downloads und schreibenden
Aktionen müssen dieselben serverseitigen Berechtigungsprüfungen verwenden.

Bei deaktiviertem Portal bleiben Bestandsprüfung, Nachweise und
Datenabgleich entsprechend den bestehenden Berechtigungen verfügbar.

Der Bereich Einladungen erklärt die Sperre und verlinkt auf die
Datenschutzeinstellungen.

Aufnahme und Versand bleiben bei deaktiviertem Portal gesperrt.

---

# 4. Gemeinsame UI- und UX-Anforderungen

## 4.1 Listen und Filter

Alle wesentlichen Listen verwenden ein einheitliches Filterkonzept.

- HTMX-Livefilter.
- Freitextsuche mit etwa 300 ms Verzögerung.
- Unmittelbare Aktualisierung bei Auswahlfeldern.
- Rückkehr auf Seite 1 bei Filteränderungen.
- Serverseitige Pagination.
- Sichtbare Trefferzahl.
- Einheitliche Zurücksetzen-Funktion.
- Verständliche Leerzustände.
- Bestehende Darstellung für responsive Tabellen.

Veraltete HTMX-Antworten dürfen neuere Ergebnisse nicht überschreiben.

Auswahlzustände müssen bei relevanten Seiten- und Filterwechseln erhalten
bleiben.

Die vollständige Bedienbarkeit ohne JavaScript bleibt gewährleistet.

## 4.2 Datenschutz bei Such- und Filterfunktionen

Personenbezogene Suchbegriffe, insbesondere Namen und E-Mail-Adressen,
dürfen nicht unbeabsichtigt in URLs, Browserhistorie oder Zugriffslogs
gespeichert werden.

Für solche Filter sind POST-Anfragen mit CSRF-Schutz und einem regulären
Formular-Fallback vorzusehen.

Unkritische Filter können GET verwenden.

Bestehende Schutzmaßnahmen bleiben erhalten:

- No-store für personenbezogene Inhalte.
- Deaktivierte HTMX-Historie für sensible Ansichten.
- Keine personenbezogenen Daten im Local Storage.
- Keine personenbezogenen Daten in Telemetrie.
- Keine unnötige Ausgabe sensibler Informationen in Fehlermeldungen.

## 4.3 Darstellung und Barrierefreiheit

- Einheitliche Statusdarstellung durch Text und ergänzende Farben.
- Ausreichender Farbkontrast.
- Keine ausschließliche Vermittlung von Informationen über Farben.
- Vollständige Tastaturbedienbarkeit.
- Nachvollziehbarer Tastaturfokus nach HTMX-Aktualisierungen.
- Verständliche Feldbeschriftungen.
- Fehlermeldungen direkt am betroffenen Feld.
- Bei längeren Formularen zusätzliche Fehlerzusammenfassung.
- Keine unnötigen verschachtelten Karten.
- Keine versteckten primären Aktionen.
- Keine unnötigen Bestätigungsdialoge.

Auf kleinen Bildschirmen dürfen Bedienelemente umbrechen.

Breite Tabellen dürfen innerhalb ihres Containers horizontal scrollbar
sein. Die gesamte Seite darf dadurch nicht horizontal scrollen.

---

# 5. PRIVACY-16.1 – Personen & Einwilligungen

## 5.1 Zielsetzung

Die Ansicht Personen & Einwilligungen ersetzt die bisherige
Datenschutzübersicht und bildet die zentrale Arbeitsoberfläche für
den laufenden Betrieb.

Administratoren sollen unmittelbar erkennen können:

- Welche Personen vorhanden sind.
- Welche Personen bereits eingeladen wurden.
- Welche Personen noch nicht reagiert haben.
- Welche Einwilligungen vorliegen.
- Welche Ablehnungen und Widerrufe bestehen.
- Bei welchen Personen Handlungsbedarf besteht.
- Welche Datensätze vorhanden oder verknüpft sind.

## 5.2 Datenbestand

Die bestehende `PrivacyOverview` bleibt die gemeinsame Datenquelle.

Die Bestandslogik bleibt erhalten.

- Eine aktive Datenschutzidentität mit verknüpften Datensätzen ergibt
  eine gemeinsame Zeile.
- Nicht verknüpftes aktives Personal erscheint eigenständig.
- Nicht verknüpfte persönliche Telefonbucheinträge erscheinen eigenständig.
- Gleiche Namen oder E-Mail-Adressen führen beim Lesen zu keiner
  automatischen Zusammenfassung.
- Technische Personalzeilen bleiben ausgeschlossen.
- Funktionskontakte bleiben ausgeschlossen.
- Historisch zusammengeführte Identitäten sind über die Details der
  verbleibenden Identität verfügbar.

## 5.3 Seitenaufbau

Beispielhafte Darstellung:

    Datenschutzverwaltung

    Einladungen    Datenabgleich    [ Personen & Einwilligungen ]
    ─────────────────────────────────────────────────────────────

    248 Personen    196 Erklärungen    32 Offen    4 Versandfehler

    [ Suche ... ]  [ Alle Wachen ]  [ Status ]  [ Weitere Filter ]

    Person         Wache   Einladung   Personal   Telefonbuch   Berichte
    -------------------------------------------------------------------
    Max Muster     F-291   Versendet   Ja         Ja           Ja
    Erika Muster   F-291   Versendet   Offen      Offen        Offen
    Peter Beispiel F-291   Versendet   Ja         Nein         Ja

Die Zahlen und Inhalte dienen ausschließlich der Veranschaulichung.

## 5.4 Tabellenspalten

| Spalte | Inhalt |
|---|---|
| Person | Anzeigename als Link zur Detailansicht |
| Wache | Bestehende Wachenzuordnung |
| Einladung | Aktueller Einladungs- und Versandstatus |
| Personal | Entscheidung zur Personalverwaltung und Datenbestand |
| Telefonbuch | Entscheidung zum Telefonbuch und Datenbestand |
| Berichte | Entscheidung zum Berichtsempfang |

Die E-Mail-Adresse wird unterhalb des Namens nicht mehr angezeigt.

Sie bleibt über die Suche auffindbar und in der Detailansicht verfügbar.

Bei fehlendem Namen wird eine neutrale unterscheidbare Kurzreferenz
verwendet.

Die bisherige Spalte „Handlungsbedarf“ entfällt.

Die Begriffe „operativ“, „Projektion“ und „Identitätsfamilie“ werden
aus der Benutzeroberfläche entfernt.

Interne Modellbezeichnungen dürfen weiterhin in der technischen
Dokumentation verwendet werden.

## 5.5 Darstellung der Entscheidungen

| Status | Darstellung |
|---|---|
| Eingewilligt | Grün |
| Abgelehnt | Rot |
| Widerrufen | Rot |
| Offen | Gelb beziehungsweise Warnfarbe |
| Keine Entscheidung | Neutral |
| Nicht zutreffend | Gedankenstrich |

Die vorhandenen Datensätze werden als kompakte Sekundärinformation in
den jeweiligen Spalten dargestellt.

Beispiel:

    Personal
    Eingewilligt
    Datensatz vorhanden

Eine bestehende wirksame Ablehnung bleibt auch dann sichtbar, wenn
der entsprechende Personaldatensatz oder Telefonbucheintrag nicht mehr
vorhanden ist.

## 5.6 Einladungsstatus

Unterstützte verständliche Darstellungen:

- Noch nicht eingeladen.
- Vorgemerkt.
- Im Versand.
- Versendet.
- Fehlgeschlagen.
- Versand unklar.

Fehlende Voraussetzungen wie eine fehlende E-Mail-Adresse oder ein
entzogener Zugang werden eindeutig ausgewiesen.

„Versendet“ beschreibt die erfolgreiche Annahme durch den Mailprovider.

Es wird keine Aussage über das tatsächliche Lesen oder Öffnen einer
E-Mail getroffen.

## 5.7 Kennzahlen und Handlungsbedarf

Oberhalb der Tabelle stehen kompakte anklickbare Kennzahlen.

- Alle Personen.
- Erklärung vorhanden.
- Antwort offen.
- Versandproblem.

Die Kennzahlen fungieren gleichzeitig als Schnellfilter.

Sie beziehen sich auf den durch Suche und Wache eingegrenzten Bestand
vor Anwendung des jeweiligen Statusfilters.

Kennzahl und zugehöriger Filter müssen dieselben fachlichen Kriterien
verwenden.

Die Kennzahlen dürfen sich überschneiden.

| Anzeige | Verbindliche Bedeutung |
|---|---|
| Alle Personen | Anzahl der dargestellten Bestandszeilen |
| Erklärung vorhanden | Mindestens eine abgegebene Erklärung der zugeordneten Person einschließlich zusammengeführter Vorgänger |
| Antwort offen | Mindestens eine aktuell erwartete und anwendbare Entscheidung fehlt |
| Versandproblem | Letzter Versand fehlgeschlagen oder Ausgang unklar |
| Handlungsbedarf | Bestehende fachliche Hinweise zu offenen Entscheidungen und Zuordnungen |

Eine Ablehnung zählt als abgegebene Entscheidung.

Eine neue Zweckrevision kann trotz früherer Erklärung eine erneute
Entscheidung erforderlich machen.

Ablehnungen und Widerrufe erzeugen allein weder eine fehlende Antwort
noch eine Aufforderung zum erneuten Versand.

Die bisherige fachliche Handlungsbedarfslogik bleibt erhalten.

Fehlende Formularzuordnungen führen direkt zur Portalkonfiguration.

Identitätskonflikte führen direkt zum Datenabgleich.

Die Hinweise auf dem allgemeinen Dashboard bleiben erhalten.

## 5.8 Filter

Standardmäßig werden drei Filter angezeigt.

| Filter | Optionen |
|---|---|
| Suche | Name oder E-Mail-Adresse |
| Wache | Alle oder einzelne Wache |
| Status | Alle, noch nicht eingeladen, Antwort offen, Erklärung vorhanden, Handlungsbedarf, Versandproblem |

Unter „Weitere Filter“ werden zusätzliche Filter angeboten.

- Verarbeitungszweck.
- Einzelne Entscheidung.
- Genauer Versandstatus.
- Vorhandene Datensätze.

Aktive Zusatzfilter müssen auch bei eingeklapptem Filterbereich erkennbar
bleiben.

## 5.9 Detailansicht

Die Detailansicht enthält weiterhin:

- Name.
- Dienstliche E-Mail-Adresse.
- Wachenzuordnung.
- Verknüpfte Personaldatensätze.
- Verknüpfte Telefonbucheinträge.
- Einladungsstatus.
- Zugangsstatus.
- Aktuelle Entscheidungen.
- Historische Erklärungen.
- Nachweise.
- Berechtigte administrative Aktionen.

Bei bestehenden Identitätskonflikten wird direkt auf den betreffenden
Fall im Datenabgleich verwiesen.

## 5.10 Erneuter Einladungsversand

Personen können ausgewählt und über die Aktion „Erneut einladen“
in den zentralen Einladungsentwurf übernommen werden.

Die abschließende Prüfung und Bestätigung erfolgt über denselben
Versandworkflow wie bei einer erstmaligen Einladung.

Bis zur Implementierung von PRIVACY-16.2 bleibt der bisherige
Versandworkflow erreichbar.

Nach Abschluss von PRIVACY-16.2 existiert ausschließlich der gemeinsame
Versandworkflow.

---

# 6. PRIVACY-16.2 – Einladungsverwaltung

## 6.1 Zielsetzung

Die administrative Aufnahme und Einladung von Mitgliedern wird in
einem zentralen Arbeitsablauf zusammengeführt.

Administratoren können Empfänger aus mehreren Quellen sammeln,
kontrollieren, ergänzen und entfernen, bevor dauerhaft Änderungen
am Datenbestand vorgenommen werden.

## 6.2 Zentraler Einladungsentwurf

Die Liste „Geplante Einladungen“ steht im Mittelpunkt der Seite.

Oberhalb der Liste befinden sich dauerhaft sichtbare Aktionen.

- Personal auswählen.
- Telefonbuch auswählen.
- Manuell hinzufügen.
- CSV importieren.
- CSV-Vorlage herunterladen.

Keine dieser Aktionen darf in einem Sammelmenü verborgen sein.

Beispielhafte Darstellung:

    Einladungen vorbereiten

    [ Personal auswählen ]     [ Telefonbuch auswählen ]
    [ Manuell hinzufügen ]     [ CSV importieren ]  [ CSV-Vorlage ]

    -------------------------------------------------------------

    Geplante Einladungen                              24 Personen

    21 Versandbereit       2 E-Mail fehlt       1 Zu prüfen

    [ Name oder E-Mail suchen ... ]  [ Alle Status ]

    Person         Wache   E-Mail          Herkunft     Status
    -------------------------------------------------------------
    Max Muster     F-291   max@...         Personal     Bereit
    Erika Muster   F-291   [ Ergänzen ]    Telefonbuch  Fehlt
    Peter Beispiel F-291   peter@...       CSV          Konflikt

    -------------------------------------------------------------

    [ Liste leeren ]                   [ Versand prüfen (21) ]

## 6.3 Inhalt der Empfängerliste

Jeder Empfängereintrag enthält:

- Name, soweit verfügbar.
- Wache.
- E-Mail-Adresse.
- Herkunft des Datensatzes.
- Bisheriger Erklärungsstand.
- Versandbereitschaft.
- Aktion zum Entfernen.

Fehlende E-Mail-Adressen können direkt in der Liste ergänzt werden.

Abweichungen von einer bereits bestätigten E-Mail-Adresse führen zur
vorhandenen geprüften Adresskorrektur.

Einladungen dürfen keine fremden E-Mail-Adressen überschreiben oder
entzogene Zugänge erneut freigeben.

## 6.4 Verhalten des Entwurfs

| Aktion | Verhalten |
|---|---|
| Person hinzufügen | Aufnahme in den Entwurf |
| Person entfernen | Entfernung ausschließlich aus dem Entwurf |
| Liste leeren | Entwurf nach Bestätigung verwerfen |
| E-Mail ergänzen | Bearbeitung innerhalb des Entwurfs |
| Doppelte Auswahl | Keine doppelte Einladung |
| Identitätskonflikt | Kennzeichnung und Verlinkung zum Datenabgleich |
| Fehlende E-Mail | Ergänzung vor Versand erforderlich |
| Bereits eingeladen | Hinweis und bewusste Auswahl für erneuten Versand |
| Erklärung vorhanden | Sichtbarer Hinweis |
| Versand vorgemerkt | Entsprechende Einträge aus dem Entwurf entfernen |
| Fehlerhafte Einträge | Im Entwurf behalten |

Vor der endgültigen Versandbestätigung darf die Planung keine
dauerhaften Änderungen verursachen.

Insbesondere dürfen durch die reine Planung keine folgenden Änderungen
erfolgen:

- Erstellung dauerhafter Datenschutzidentitäten.
- Erstellung von Personaldatensätzen.
- Erstellung von Telefonbucheinträgen.
- Dauerhafte Verknüpfung von Datensätzen.
- Änderung bestehender E-Mail-Adressen.
- Freischaltung von Portalzugängen.
- Erstellung von Versandaufträgen.
- Änderung bestehender Einwilligungen.

Dies gilt auch für bisherige Aufnahme-Endpunkte.

Eigene bewusst ausgelöste Korrekturen im Datenabgleich behalten ihre
bisherigen Schutzmaßnahmen.

## 6.5 Technische Speicherung

Der Einladungsentwurf wird serverseitig unter Verwendung der bestehenden
Datenbank-Session gespeichert.

| Eigenschaft | Festlegung |
|---|---|
| Zuordnung | Administrator, Sitzung und Department |
| Maximale Größe | 500 eindeutige Empfänger |
| Gültigkeit | Zwei Stunden ohne Entwurfsaktivität |
| Abmeldung | Entwurf verwerfen |
| Browser-Speicherung | Keine |
| Gemeinsame Entwürfe | Nicht vorgesehen |
| Dauerhafte Speicherung | Nicht vorgesehen |

Bei bestehenden Datensätzen werden möglichst nur Referenzen,
Prüfinformationen und notwendige Ergänzungen gespeichert.

CSV-Rohdaten werden nach der Verarbeitung verworfen.

Die Gültigkeit des Entwurfs wird serverseitig kontrolliert.

Abgelaufene Entwürfe sind nicht mehr verwendbar. Restdaten werden
beim nächsten Zugriff beziehungsweise über die vorhandene regelmäßige
Bereinigung entfernt.

Die Entwurfsfrist verlängert keine Anmeldesitzung.

Änderungen werden gegen die aktuelle Entwurfsrevision geprüft.

Parallele Browser-Tabs dürfen Einträge weder unbemerkt überschreiben
noch nach dem Versand zurückbringen.

Bei abgelaufenen oder veralteten Ansichten wird der Administrator
verständlich zum erneuten Laden aufgefordert.

## 6.6 Auswahl aus Personal und Telefonbuch

Für Personal und Telefonbuch werden getrennte Auswahllisten mit
identischem Bedienkonzept bereitgestellt.

Beispiel:

    Personal auswählen

    [ Suche ]  [ Alle Wachen ]  [ Erklärung ]  [ E-Mail ]

    ☐ Alle 146 gefilterten Personen auswählen

    ☐ Name             Wache   E-Mail            Erklärung
    -------------------------------------------------------
    ☐ Max Muster       F-291   max@...           Vorhanden
    ☐ Erika Muster     F-291   –                 Offen
    ☐ Peter Beispiel   F-291   peter@...         Offen

    [ Zurück ]                    [ 2 Personen übernehmen ]

Standardmäßig werden auch Datensätze ohne hinterlegte E-Mail-Adresse
angezeigt.

### Filter

| Filter | Optionen |
|---|---|
| Suche | Name und E-Mail-Adresse |
| Wache | Alle oder einzelne Wache |
| Erklärung | Alle, vorhanden, nicht vorhanden |
| E-Mail | Alle, vorhanden, fehlt |

Der kompakte Erklärungsstatus unterscheidet eine fehlende Zuordnung
von einer bereits verknüpften Person ohne Erklärung.

Die Auswahl bleibt beim Blättern und Filtern erhalten.

Folgende Aktionen sind eindeutig zu unterscheiden:

- Diese Seite auswählen.
- Alle gefilterten Personen aufnehmen.
- Auswahl aufheben.
- Ausgewählte Personen übernehmen.

„Alle gefilterten Personen aufnehmen“ ermittelt die Treffer serverseitig
über sämtliche Ergebnisseiten.

Die Aktion übernimmt eine feste Auswahl zum Zeitpunkt der Ausführung.
Spätere Filteränderungen verändern diese Auswahl nicht.

Bereits enthaltene Personen zählen nicht erneut.

Wird die Grenze von 500 Empfängern überschritten, bleibt der Entwurf
unverändert.

Eine verständliche Meldung nennt die noch verfügbaren Plätze und
fordert zur Eingrenzung der Auswahl auf.

## 6.7 Manuelle Aufnahme

Die manuelle Aufnahme verwendet das bestehende Kurzformular.

- Dienstliche E-Mail-Adresse.
- Vorname optional.
- Nachname optional.
- Wache optional.

Die Übernahme erstellt eine Entwurfszeile.

Eine bereits anderweitig belegte oder entzogene Adresse wird nach den
bestehenden Regeln geprüft.

Die Bestätigung der E-Mail-Aktualität erfolgt erst vor dem endgültigen
Versand.

## 6.8 CSV-Import

Die vorhandene CSV-Verarbeitung wird wiederverwendet.

Der Administrator erhält eine direkt herunterladbare CSV-Vorlage.

Beispiel:

    email;station
    alex.beispiel@example.org;Bramfeld
    kim.beispiel@example.org;

### Format

| Eigenschaft | Festlegung |
|---|---|
| Zeichencodierung | UTF-8 |
| BOM bei Downloadvorlage | Ja |
| Standardtrennzeichen | Semikolon |
| Alternativ zulässig | Komma |
| Pflichtspalte | email |
| Optionale Spalte | station |
| Maximale Dateigröße | 64 KiB |
| Maximale Datenzeilen | 100 |

Die bereitgestellte CSV-Vorlage muss mit dem eigenen Parser
automatisiert getestet werden.

### Importvorschau

Die Vorschau enthält:

- Zeilennummer.
- E-Mail-Adresse.
- Wache.
- Validierungsergebnis.
- Konkrete Fehlerbeschreibung.

Unbekannte oder mehrdeutige Wachenzuordnungen müssen korrigiert werden.

Die Aktion „Gültige Zeilen übernehmen“ übernimmt ausschließlich
geprüfte Zeilen in die Empfängerliste.

Die Anzahl ausgelassener Zeilen wird angezeigt.

Der Import löst keinen Versand aus und verlangt keine zusätzliche
Bestätigung der E-Mail-Aktualität.

## 6.9 Duplikate und Konflikte

Die doppelte Auswahl derselben bestätigten Identität wird zu einer
Einladung zusammengefasst.

Identische Eingabezeilen werden ebenfalls dedupliziert.

Abweichende Personen hinter derselben E-Mail-Adresse bleiben bis zur
Klärung gesperrt.

Eine automatische Zusammenführung von Datenschutzidentitäten anhand
von Name oder E-Mail-Adresse ist ausgeschlossen.

Konflikte erhalten eine direkte Verlinkung zum Datenabgleich.

## 6.10 Versandprüfung

Die Aktion „Versand prüfen“ öffnet eine abschließende Vorschau.

Die Vorschau enthält:

- Anzahl der tatsächlich vorgesehenen Empfänger.
- Namen und E-Mail-Adressen.
- Absender.
- Veröffentlichte Formularversion.
- Betreff.
- Vollständigen E-Mail-Text.
- Automatisch ergänzte Portaladresse.
- Anzahl und Gründe zurückgestellter Empfänger.
- Kennzeichnung bewusst erneut eingeladener Personen.

Der Entwurf bleibt bis zur endgültigen Bestätigung bearbeitbar.

Der Administrator muss genau einmal je Versandgruppe bestätigen:

„Ich bestätige, dass die angezeigten E-Mail-Adressen aktuell und den
jeweiligen Personen persönlich zugeordnet sind.“

Die abschließende Aktion lautet:

„N Einladungen versenden“

## 6.11 Versandgruppen

Je bestätigtem Versandvorgang sind maximal 100 Empfänger zulässig.

Bei größeren Entwürfen zeigt die Vorschau die konkret ausgewählte
Versandgruppe und die Anzahl der verbleibenden Personen.

Weitere Gruppen erfordern jeweils eine bewusste Freigabe.

Es erfolgt kein automatischer Folgeversand.

Bereits eingeladene Personen werden ausschließlich über die bewusst
gewählte Aktion „Erneut einladen“ berücksichtigt.

Unklare frühere Versandresultate werden ausdrücklich erläutert.

## 6.12 Transaktionssicherheit

Die Versandbestätigung wird serverseitig an folgende Informationen
gebunden:

- Administrator.
- Sitzung.
- Department.
- Entwurfsrevision.
- Konkrete Empfänger.
- E-Mail-Adressen und Zuordnungen.
- Wiederholungsabsicht.
- Angezeigte Veröffentlichung.
- Versandgruppe.

Die Vorschau verfällt nach 15 Minuten.

Änderungen an Empfängern oder Vorlage erfordern eine neue Vorschau.

Beim endgültigen Versand werden unter den bestehenden Sperren erneut
geprüft:

- Administratorberechtigung.
- Departmentstatus.
- Portalstatus.
- Veröffentlichte Formularversion.
- E-Mail-Adressen.
- Domainbeschränkungen.
- Identitätszuordnungen.
- Zugangsberechtigungen.
- Mailprovider.
- Versandlimits.

Die notwendigen dauerhaften Aufnahmen und Versandaufträge der
bestätigten Gruppe werden gemeinsam in einer Transaktion gespeichert.

Ist eine Zeile inzwischen ungültig, wird die gesamte Gruppe
zurückgerollt.

Betroffene Einträge bleiben zur Korrektur sichtbar.

Erst nach erfolgreichem Commit erscheint:

„N Einladungen zum Versand vorgemerkt.“

Doppelklicks, Browser-Wiederholungen und erneute Übermittlungen derselben
Bestätigung dürfen keine weiteren Versandaufträge erzeugen.

Der bestehende Worker übernimmt den tatsächlichen Versand.

Ein späterer Providerfehler bleibt im Versandstatus sichtbar.

## 6.13 Inhalt der Einladung

Die Einladung enthält weiterhin die veröffentlichte Einladungsvorlage
und die allgemeine Portaladresse.

Ein persönlicher Magic Link wird erst auf ausdrückliche Anforderung
des Mitglieds versendet.

Eine Einladung verändert keine Entscheidung.

Bestehende Versandlimits, Schutzmaßnahmen gegen Mehrfachversand und
die Behandlung unklarer Versandresultate bleiben erhalten.

---

# 7. PRIVACY-16.3 – Datenabgleich

## 7.1 Zielsetzung

Der Datenabgleich schafft eine zentrale Arbeitsoberfläche zur
Konsolidierung von:

- Datenschutzidentitäten.
- Personaldatensätzen.
- Persönlichen Telefonbucheinträgen.

Die bestehenden Funktionen zur Identitätszuordnung, Konfliktprüfung,
Korrektur und Zusammenführung werden in einem nachvollziehbaren
Arbeitsablauf zugänglich gemacht.

## 7.2 Datenmodell

Die Datenschutzidentität bildet weiterhin das Zentrum der Zuordnung.

    Datenschutzidentität
    ├── Personaldatensatz
    ├── Telefonbucheintrag
    ├── Weiterer Telefonbucheintrag
    ├── Historische Datenschutzidentitäten
    └── Einwilligungsnachweise

Eine Datenschutzidentität kann folgende Verknüpfungen besitzen:

- Keinen oder einen aktiven Personaldatensatz.
- Keinen, einen oder mehrere persönliche Telefonbucheinträge.
- Historische Datenschutzidentitäten nach einer Zusammenführung.
- Sämtliche zugehörigen Einwilligungsnachweise.

Die UUID bleibt die technische Identität.

E-Mail-Adresse, Name und Wachenzuordnung sind Merkmale zur Prüfung
möglicher Zusammenhänge.

## 7.3 Arbeitsliste

Beispielhafte Darstellung:

    Datenabgleich                               [ Daten abgleichen ]

    8 Zuordnungen prüfen     3 Duplikate     12 Ohne Zuordnung

    [ Name oder E-Mail ]  [ Alle Wachen ]  [ Prüfstatus ]

    Person        Datenschutz   Personal    Telefonbuch   Status
    ---------------------------------------------------------------
    Max Muster    Vorhanden     Vorhanden   –             Vorschlag
    Erika Muster  Vorhanden     –           –             Unverknüpft
    Peter Muster  Vorhanden     Vorhanden   Vorhanden     Verknüpft

Die Liste enthält:

- Person.
- Wache.
- Datenschutzidentität vorhanden.
- Personaldatensatz vorhanden.
- Telefonbucheintrag vorhanden.
- Prüfstatus.

Die anklickbaren Kennzahlen unterscheiden Fälle von Personen.

Ein einzelner Konflikt kann mehrere Datensätze betreffen.

## 7.4 Prüfstatus und Aktionen

| Situation | Aktion |
|---|---|
| Datenschutzidentität ohne Fachdaten | Personal oder Telefonbucheintrag suchen und verknüpfen |
| Personal ohne Datenschutzidentität | Bestehende Identität suchen oder zur Einladung vormerken |
| Telefonbuch ohne Datenschutzidentität | Bestehende Identität suchen oder zur Einladung vormerken |
| Zuordnungsvorschlag | Gemeinsamkeiten und Unterschiede prüfen |
| Falsche Zuordnung | Verbindung lösen oder ersetzen |
| Zwei Datenschutzidentitäten | Vergleichen und Zusammenführung prüfen |
| Konflikt | Ursache und zulässigen Korrekturweg anzeigen |
| Bestätigte Verknüpfung | Vorhandene Verbindungen anzeigen |

Eine unverknüpfte Datenschutzidentität kann fachlich korrekt sein.

Sie erzeugt allein keine Fehlermeldung.

## 7.5 Daten abgleichen

Die Aktion „Daten abgleichen“ startet die bestehende
Identitätsabgleichslogik über einen bewussten POST.

Ein Hinweis erklärt, dass bestehende eindeutige Zuordnungsregeln
Verknüpfungen herstellen können.

Das Laden, Suchen oder Filtern einer Liste darf niemals
Zuordnungen verändern.

Die bestehenden Regeln zur automatischen Zuordnung bleiben erhalten.

Es werden keine neuen unscharfen Matching-Verfahren eingeführt.

## 7.6 Detailansicht

Für komplexe Identitätsprüfungen wird eine eigene Detailseite
verwendet.

Die Seite enthält folgende Bereiche:

### Datenschutzidentität

- Name.
- Dienstliche E-Mail-Adresse.
- Wache.
- Zugangsstatus.
- Entscheidungsstand.

### Personal

- Bestehender Personaldatensatz.
- Vorgeschlagene Zuordnungen.
- Suche nach einem Personaldatensatz.
- Verknüpfung herstellen.
- Verknüpfung lösen oder korrigieren.

### Telefonbuch

- Bestehende Telefonbucheinträge.
- Vorgeschlagene Zuordnungen.
- Suche nach weiteren Einträgen.
- Eintrag hinzufügen.
- Verknüpfung lösen oder korrigieren.

### Weitere Datenschutzidentitäten

- Mögliche Duplikate.
- Manuelle Auswahl einer weiteren Identität.
- Vergleich der Identitäten.
- Zusammenführung prüfen.

Die Suche bleibt auf das eigene Department beschränkt.

## 7.7 Vergleich und Zusammenführung

Bei möglichen Duplikaten werden beide Datenschutzidentitäten
nebeneinander dargestellt.

Auf mobilen Geräten erfolgt die Darstellung untereinander.

Unterschiede werden visuell hervorgehoben.

Vor der Bestätigung müssen erkennbar sein:

- Verbleibende Datenschutzidentität.
- Zu übernehmende Datenschutzidentität.
- Vorhandene Personaldatensätze.
- Vorhandene Telefonbucheinträge.
- E-Mail-Adressen.
- Vorhandene Erklärungen.
- Bestehende Ablehnungen und Widerrufe.
- Auswirkungen auf den Portalzugang.
- Auswirkungen auf bestehende Zuordnungen.

Die manuelle Auswahl einer weiteren Datenschutzidentität ist auch
ohne automatischen Vorschlag möglich.

## 7.8 Sicherheitsregeln

Die vorhandenen Services für Abgleich, Korrektur und Zusammenführung
bleiben maßgeblich.

Verknüpfen und Zusammenführen sind getrennte Aktionen.

Eine Zusammenführung erfordert eine ausdrückliche Auswahl der
verbleibenden Identität.

Für Korrektur und Zusammenführung gelten die vorhandene erneute
Authentifizierung und ein anschließender bewusster POST.

Veraltete Prüfstände führen zu einer erneuten Prüfung.

Verbindliche Regeln:

- Keine automatische Zusammenführung von Datenschutzidentitäten.
- Keine Zusammenführung allein aufgrund identischer Namen.
- Keine Zusammenführung allein aufgrund identischer E-Mail-Adressen.
- Keine abteilungsübergreifenden Verknüpfungen.
- Keine Zusammenführung zweier aktiver Personaldatensätze.
- Keine Veränderung historischer Nachweise.
- Keine implizite Zustimmung durch Zusammenführung.
- Keine unbemerkte Wiederherstellung entzogener Zugänge.
- Keine automatische Umgehung bestehender Ablehnungen.

Historische Erklärungen und Nachweise bleiben an ihren ursprünglichen
UUIDs gebunden.

Bestehende Audit-, Sperr- und Veröffentlichungsregeln bleiben erhalten.

---

# 8. PRIVACY-16.4 – Mitgliederportal

## 8.1 Zielsetzung

Das Mitgliederportal wird hinsichtlich Orientierung, Bedienbarkeit,
Lesbarkeit und mobiler Nutzung grundlegend überarbeitet.

Ein Mitglied soll unmittelbar erkennen können:

- Welche Entscheidungen bereits getroffen wurden.
- Welche Entscheidungen noch erforderlich sind.
- Wie eine Entscheidung geändert werden kann.
- Wie eine Einwilligung widerrufen werden kann.
- Wo die eigenen Nachweise verfügbar sind.
- Wo die Datenschutzinformationen eingesehen werden können.

## 8.2 Einheitliche Navigation

Alle angemeldeten Mitgliederseiten verwenden dieselbe Kopfzeile.

    FireDash                                      Abmelden
    Feuerwehr Hamburg

    Meine Entscheidungen    Meine Nachweise    Datenschutz
    ──────────────────────────────────────────────────────

Die Navigation enthält:

- Meine Entscheidungen.
- Meine Nachweise.
- Datenschutz.

Die Aktion „Abmelden“ befindet sich auf allen Seiten an derselben
Position rechts oben.

Der aktive Navigationsbereich wird eindeutig hervorgehoben.

Nachweisdetails gehören zum Bereich „Meine Nachweise“.

Formular und Widerruf gehören zum Bereich „Meine Entscheidungen“.

Das Impressum bleibt über den Footer erreichbar.

Die Administrator-Sidebar wird im Mitgliederportal nicht verwendet.

Der öffentliche Einstieg und das Anmeldeverfahren bleiben unverändert.

## 8.3 Meine Entscheidungen

Die Startseite zeigt zuerst die Anzahl noch erforderlicher Entscheidungen
und eine primäre Aktion.

Abhängig vom bisherigen Stand:

- Erklärung abgeben.
- Entscheidungen ändern.

Beispielhafte Darstellung:

    Meine Entscheidungen

    Sie haben zu allen aktuellen Verarbeitungszwecken eine
    Entscheidung abgegeben.

    [ Entscheidungen ändern ]

    -------------------------------------------------------

    Digitale Personalverwaltung              Eingewilligt
    Zuletzt entschieden am 17.12.2026

    ▸ Beschreibung anzeigen

                              Einwilligung widerrufen

    -------------------------------------------------------

    Telefonbuch                              Abgelehnt
    Zuletzt entschieden am 17.12.2026

    ▸ Beschreibung anzeigen

    -------------------------------------------------------

    Empfang von Einsatzberichten             Eingewilligt

    ▸ Beschreibung anzeigen

                              Einwilligung widerrufen

    -------------------------------------------------------

    Alle Einwilligungen widerrufen

Jeder Verarbeitungszweck enthält:

- Titel.
- Aktuellen Status.
- Gegebenenfalls Entscheidungsdatum.
- Aufklappbaren vollständigen Einwilligungstext.
- Gegebenenfalls Einzelwiderruf.

### Statusdarstellung

| Status | Darstellung |
|---|---|
| Eingewilligt | Fett und grün |
| Abgelehnt | Fett und rot |
| Widerrufen | Fett und rot |
| Entscheidung erforderlich | Deutlicher Warnhinweis |
| Erneute Entscheidung erforderlich | Deutlicher Warnhinweis mit Erklärung |

Die Beschreibungstexte sind standardmäßig eingeklappt.

Die folgenden bisherigen Links entfallen in den einzelnen
Übersichtseinträgen:

- Entscheidungsnachweis.
- Für diese Entscheidung maßgebliche Datenschutzinformationen.

Der zentrale Zugang über „Meine Nachweise“ bleibt erhalten.

Eine gespeicherte Entscheidung und ihre aktuelle Anwendbarkeit müssen
unterscheidbar sein.

Eine frühere Zustimmung darf bei inzwischen fehlenden Voraussetzungen
nicht als aktuell wirksame Berechtigung erscheinen.

## 8.4 Widerruf

Einzelne wirksame Einwilligungen müssen direkt auf der Entscheidungsseite
widerrufen werden können.

Die Möglichkeit zum vollständigen Widerruf wird separat am Ende
der Seite dargestellt.

Beide Wege behalten die bestehende Bestätigung.

Auch ältere, weiterhin widerrufbare Einwilligungen müssen auffindbar
und widerrufbar bleiben.

Die Vereinfachung der Darstellung darf den Widerruf nicht erschweren.

## 8.5 Einwilligungsformular

Das Formular bleibt eine zusammenhängende Seite.

Es wird kein mehrstufiger Wizard eingeführt.

Das Formular wird in vier optisch voneinander getrennte Bereiche
gegliedert.

### Bereich 1 – Persönliche Angaben

- Vorname.
- Nachname.
- Dienstliche E-Mail-Adresse.
- Wache.

Vorname und Nachname bleiben entsprechend den bestehenden
Anforderungen bei einer neuen Erklärung zunächst leer.

Die dienstliche E-Mail-Adresse ist schreibgeschützt.

Eine vorhandene gültige Wachenzuordnung wird entsprechend den
bisherigen Regeln vorausgewählt.

### Bereich 2 – Datenschutzinformationen

- Sichtbarer Titel.
- Versionsangabe.
- Deutlich erkennbarer aufklappbarer Bereich.
- Vollständiger Datenschutztext.

Die Datenschutzinformationen sind standardmäßig eingeklappt und
jederzeit vollständig zugänglich.

Zusätzlich bleiben sie über den Navigationspunkt Datenschutz erreichbar.

### Bereich 3 – Meine Einwilligungen

Jeder Verarbeitungszweck erhält einen eigenen optisch abgegrenzten
Abschnitt entsprechend dem Styleguide.

Enthalten sind:

- Überschrift.
- Aufklappbarer Einwilligungstext.
- Gegebenenfalls bisherige Entscheidung.
- Individuell konfigurierte Antwortmöglichkeiten.
- Gegebenenfalls Hinweise zu Abhängigkeiten.
- Feldspezifische Fehlermeldungen.

Beispiel:

    Digitale Personalverwaltung                Eingewilligt

    ▸ Beschreibung anzeigen

    ● Einwilligen               ○ Ablehnen

    -------------------------------------------------------

    Telefonbuch                                 Abgelehnt

    ▸ Beschreibung anzeigen

    ○ Einwilligen               ● Ablehnen

    -------------------------------------------------------

    Empfang von Einsatzberichten

    ▾ Beschreibung ausblenden

    Vollständiger Text des Verarbeitungszwecks ...

    ○ Einwilligen               ○ Ablehnen

Die vorhandenen individuell konfigurierten Texte der Auswahloptionen
bleiben erhalten.

### Bereich 4 – Erklärung abschließen

- Kompakte Zusammenfassung der gewählten Antworten.
- Möglichkeit zum direkten Sprung zur jeweiligen Entscheidung.
- Vollständiger konfigurierter Bestätigungstext.
- Aufklappbare Hinweise zum Widerruf.
- Primäre Aktion „Erklärung verbindlich absenden“.

Die Erklärung wird ausschließlich durch die abschließende Aktion
verbindlich gespeichert.

## 8.6 Fortschrittsanzeige

Oberhalb des Formulars wird eine kompakte Fortschrittsanzeige dargestellt.

Beispiel:

    2 von 3 Entscheidungen getroffen
    ████████████████████░░░░░░░░░░

Die Anzeige berücksichtigt die tatsächlich vorhandenen
Einwilligungsblöcke einschließlich fachlich zulässiger Vorauswahlen.

Sie darf keine Vollständigkeit suggerieren, wenn Antworten fehlen
oder widersprüchlich sind.

Die Fortschrittsanzeige wird bei Änderungen unmittelbar aktualisiert.

## 8.7 Intelligentes Ein- und Ausklappen

| Situation | Verhalten |
|---|---|
| Noch unbeantwortete Einwilligung | Text geöffnet |
| Bereits gültig beantwortete Einwilligung | Text eingeklappt |
| Mitglied wählt eine Antwort | Beschreibungstext klappt ein |
| Mitglied möchte nachlesen | Jederzeit wieder aufklappbar |
| Validierungsfehler | Betroffener Abschnitt öffnet sich |
| Neuer oder wesentlich geänderter Zweck | Geöffnet und ohne unzulässige Vorauswahl |
| Datenschutzinformationen | Eingeklappt und deutlich sichtbar zugänglich |

Eine bewusste Auswahl klappt ausschließlich den zugehörigen
Beschreibungstext ein.

Titel, Auswahlmöglichkeiten, Status und Fehlermeldungen bleiben sichtbar.

Es erfolgt kein automatischer Sprung zum nächsten Abschnitt.

Es erfolgt kein automatisches Absenden.

Der Tastaturfokus darf durch das Einklappen nicht verloren gehen.

Ohne JavaScript bleiben sämtliche Texte und Antwortmöglichkeiten
erreichbar.

Die Formularvorschau im administrativen Builder verwendet dieselbe
visuelle Gliederung.

Individuell konfigurierte Texte und Antwortbeschriftungen bleiben
unverändert erhalten.

Klartext, Zeilenumbrüche, Absätze und sichere Ausgabe gelten weiterhin.

Historische Darstellungen und Nachweise dürfen durch den gemeinsamen
Renderer keine Inhalte verlieren.

## 8.8 Abhängigkeit zwischen Personalverwaltung und Berichtsempfang

Die bestehenden fachlichen Regeln für `PERSONNEL` und `REPORT_RECIPIENT`
aus D-40 bleiben maßgeblich.

Die Benutzeroberfläche muss die technischen Datenbereiche der
Einwilligungsblöcke auswerten.

Titel, Sprache, Reihenfolge und individuell konfigurierte Texte
dürfen für die Abhängigkeitsprüfung keine Rolle spielen.

### Getrennte Einwilligungsblöcke

Wenn die digitale Personalverwaltung abgelehnt wird:

- Zustimmung zum Berichtsempfang deaktivieren.
- Eine bereits ausgewählte Zustimmung zum Berichtsempfang aus dem
  noch nicht gespeicherten Formular entfernen.
- Die ausdrückliche Ablehnung weiterhin ermöglichen.
- Einen verständlichen Hinweis anzeigen.
- Fortschrittsanzeige und Zusammenfassung aktualisieren.

Hinweistext:

„Der Empfang von Einsatzberichten setzt die Einwilligung zur digitalen
Personalverwaltung voraus.“

Die verbleibende notwendige Entscheidung muss bewusst durch das
Mitglied getroffen werden.

Bei späterer Zustimmung zur Personalverwaltung:

- Zustimmung zum Berichtsempfang wieder ermöglichen.
- Keine automatische Wiederherstellung einer entfernten Zustimmung.
- Bestehende fachliche Anforderungen an erneute Zustimmung beachten.

### Kombinierte Einwilligungsblöcke

Wenn ein einzelner veröffentlichter Einwilligungsblock sowohl
`PERSONNEL` als auch `REPORT_RECIPIENT` enthält, erfolgt weiterhin
eine gemeinsame Entscheidung entsprechend der veröffentlichten Vorlage.

Der Block darf sich nicht selbst deaktivieren.

Es wird keine künstliche zusätzliche Entscheidung erzeugt.

### Serverseitige Prüfung

Manipulierte oder widersprüchliche POST-Anfragen werden weiterhin
serverseitig abgelehnt.

Die Fehlermeldung wird beim betroffenen Verarbeitungszweck angezeigt.

Es erfolgen keine Teiländerungen.

Verbindliche Regeln:

- Keine automatische Ablehnung.
- Kein impliziter Widerruf.
- Keine automatische Zuweisung einer Berichtsempfängerrolle.
- Keine Änderung vor verbindlichem Absenden.
- Keine Aufhebung historischer Ablehnungen ohne gültige neue Erklärung.

## 8.9 Meine Nachweise

Die Nachweisübersicht wird als einfache chronologische Historie
dargestellt.

Beispiel:

    Meine Nachweise

    17.12.2026    Datenschutzerklärung       [ Anzeigen ]
    15.12.2026    Widerruf                   [ Anzeigen ]
    10.12.2026    Datenschutzerklärung       [ Anzeigen ]

Die Nachweisdetailansicht enthält:

- Abgabezeitpunkt.
- Art der Erklärung.
- Damalige Formularversion.
- Damalige Entscheidungen.
- Zugehörige damalige Datenschutzinformationen.
- Download als TXT.

Der Download des kanonischen JSON entfällt für Mitglieder.

Dies gilt einschließlich direkter Anfragen mit `?download=json`.

Solche Anfragen dürfen keine kanonischen JSON-Daten ausliefern.

Folgende Bestandteile bleiben unverändert:

- Interne kanonische Darstellung.
- Unveränderliche Snapshots.
- Prüfsummen.
- Historische Reproduktion.
- Administrative Nachweisexporte.
- Interne Nachweisführung.

## 8.10 Datenschutzinformationen

Der Navigationspunkt „Datenschutz“ zeigt die aktuelle vollständige
Veröffentlichung der Datenschutzinformationen an.

Die Darstellung unterstützt:

- Klartext.
- Zeilenumbrüche.
- Absätze.
- Unicode.
- Lange Texte.
- Mobile Darstellung.

Die zugehörigen historischen Datenschutzinformationen bleiben
über die jeweiligen Nachweise erreichbar.

---

# 9. Performance und Ressourcenverbrauch

## 9.1 Allgemeine Anforderungen

- Serverseitige Filterung.
- Serverseitige Pagination.
- Keine vollständige Übertragung großer Datenbestände an den Browser.
- Keine einzelnen Datenbankabfragen je Tabellenzeile.
- Keine vollständigen Nachweisdokumente für administrative Listen laden.
- Keine vollständigen Einwilligungstexte für administrative Listen laden.
- Keine automatischen Datenabgleiche beim Öffnen einer Seite.
- Keine unnötigen externen Netzwerkaufrufe.
- Bestehende Datenbankabfragen wiederverwenden.

## 9.2 Performanceziele

| Bereich | Ziel |
|---|---|
| Personenübersicht mit einem Datensatz | Bestehendes Budget von 19 Abfragen |
| Personenübersicht mit 225 Datensätzen | Bestehendes Budget von 19 Abfragen |
| Bestandsliste | Maximal 100 Zeilen je Seite |
| Einladungsentwurf | Maximal 500 Empfänger |
| Versandgruppe | Maximal 100 Empfänger |
| CSV-Import | Maximal 100 Datenzeilen |
| Navigation auf fachfremden Seiten | Keine zusätzlichen Datenschutzabfragen |

Bestehende Performance-Regressionstests dürfen nicht gelockert werden.

Für neue Listen und Massenauswahl sind Abfragezahl und Laufzeit
mit kleinen und größeren Datenbeständen zu messen.

Die gemeinsame Navigation darf keine zusätzlichen Datenschutzabfragen
auf fachfremden Seiten verursachen.

## 9.3 Speicherarchitektur

Die bestehende Datenbank-Session und vorhandene Bereinigungsarchitektur
werden bevorzugt.

Eine neue dauerhafte fachliche Tabelle für Einladungsentwürfe ist
nicht vorgesehen.

Falls parallele Änderungen, Ablauf oder Wiederholschutz damit nicht
verlässlich umgesetzt werden können, ist vor einer Schemaänderung
eine gesonderte Architekturentscheidung erforderlich.

---

# 10. Datenschutz und Sicherheit

Die bestehenden technischen Schutzmaßnahmen bleiben vollständig
erhalten.

- Mandantentrennung.
- Serverseitige Autorisierung.
- MFA und erneute Authentifizierung.
- CSRF-Schutz.
- Sitzungsschutz.
- Wiederholschutz.
- Transaktionssicherheit.
- Bestehende Datenbanksperren.
- Integritätsprüfung.
- Unveränderliche Nachweise.
- Bestehende Aufbewahrung.
- Bestehende Löschmechanismen.
- Bestehende Backup- und Restore-Regeln.

Alle neuen Endpunkte müssen die bestehenden Schutzmaßnahmen anwenden.

Alte Endpunkte dürfen den neuen Bestätigungsablauf nicht umgehen.

Personenbezogene Inhalte, Adressen, Zugangstokens und Einwilligungstexte
dürfen nicht zusätzlich in Anwendungslogs oder Audit-Metadaten
gespeichert werden.

Einladungsentwürfe dürfen keine zusätzlichen dauerhaften
personenbezogenen Datenbestände erzeugen.

Die bestehende Audit-Infrastruktur ist für relevante fachliche
Änderungen wiederzuverwenden.

Eine automatische Portalaktivierung durch Installation,
Veröffentlichung oder Konfigurationsänderung ist ausgeschlossen.

---

# 11. Nicht Bestandteil von PRIVACY-16

Folgende Erweiterungen gehören ausdrücklich nicht zum Projektumfang:

- Zusätzliches Datenschutz-Dashboard.
- Grafische Statistiken und Auswertungen.
- Automatische Erinnerungsmails.
- Automatischer erneuter Einladungsversand.
- Gemeinsame Einladungsentwürfe mehrerer Administratoren.
- Dauerhaft gespeicherte Empfängerlisten.
- Neue Benutzerkonten.
- Neue Berechtigungsrollen.
- Externe Identitätsdienste.
- Neue externe Infrastruktur.
- Neue Messaging-Dienste.
- Neue Frontend-Frameworks.
- Mehrstufiger Formularwizard.
- Markdown- oder HTML-Editor.
- Änderungen an der fachlichen Einwilligungslogik.
- Änderungen an Aufbewahrungsfristen.
- Änderungen am Nachweisformat.
- Änderungen der Tablet-Schnittstellen.
- Änderungen am Report Transfer.
- Änderungen der Backup-Aufbewahrung.
- Änderungen an der Schlüsselverwaltung.
- Automatische Zusammenführung von Datenschutzidentitäten.

---

# 12. Implementierungspakete

## PRIVACY-16.1 – Navigation und Personenübersicht

### Umfang

- Integration in Administration.
- Umbenennung in Datenschutzverwaltung.
- Horizontale Unternavigation.
- Gemeinsamer Seitenkopf.
- Neue Personen- und Einwilligungsübersicht.
- Vereinfachte Statusdarstellung.
- Anklickbare Kennzahlen.
- Vereinfachte Filter.
- HTMX-Livefilter.
- Verknüpfung mit bestehenden Detailansichten.
- Performance-Regressionstests.

### Abschlusskriterium

Die neue Grundstruktur und die Personenübersicht funktionieren
vollständig.

Bestehende Funktionen bleiben erreichbar.

Neue Unterpunkte führen bis zur jeweiligen Umstellung zu
funktionsfähigen bisherigen Abläufen.

## PRIVACY-16.2 – Einladungsverwaltung

### Umfang

- Serverseitiger Einladungsentwurf.
- Zentrale Empfängerliste.
- Manuelle Aufnahme.
- Auswahl aus Personal.
- Auswahl aus Telefonbuch.
- Gefilterte Massenauswahl.
- CSV-Import.
- CSV-Vorlage.
- Dublettenprüfung.
- Ergänzung fehlender E-Mail-Adressen.
- Versandvorschau.
- Einmalige Adressbestätigung.
- Transaktionsgesicherter Versand.
- Erneute Einladung.

### Abschlusskriterium

Alle Aufnahmequellen münden in denselben Einladungsentwurf und
denselben bestätigten Versandworkflow.

Es entstehen keine vorzeitigen Portalzugänge oder dauerhaften
Datenänderungen durch die Vorbereitung.

## PRIVACY-16.3 – Datenabgleich

### Umfang

- Eigene Arbeitsliste.
- Statuskennzahlen.
- Livefilter.
- Zuordnungsdetailseite.
- Manuelle Verknüpfung.
- Korrektur bestehender Verbindungen.
- Zuordnung bisher unverknüpfter Datenschutzidentitäten.
- Duplikatprüfung.
- Vergleich zweier Identitäten.
- Bestehende Zusammenführungslogik.
- Audit- und Berechtigungsregressionen.

### Abschlusskriterium

Unverknüpfte Datenschutzidentitäten können mit Personal und
Telefonbuch verbunden werden.

Konflikte und Duplikate können nachvollziehbar und unter Erhalt
aller historischen Nachweise bearbeitet werden.

## PRIVACY-16.4 – Mitgliederportal

### Umfang

- Einheitliche Mitgliedernavigation.
- Überarbeitete Startseite.
- Farbige Entscheidungsdarstellung.
- Aufklappbare Texte.
- Gegliedertes Formular.
- Fortschrittsanzeige.
- Dynamische Abhängigkeit zum Berichtsempfang.
- Entscheidungszusammenfassung.
- Vereinfachte Nachweisübersicht.
- Entfernung des JSON-Downloads für Mitglieder.
- Mobile Optimierung.
- Anpassung der Formularvorschau.

### Abschlusskriterium

Das Mitgliederportal ist auf Desktop und Smartphone vollständig
bedienbar.

Entscheidungen, Widerrufe und historische Nachweise bleiben
fachlich korrekt und zugänglich.

## PRIVACY-16.5 – Integrierte Gesamtabnahme

### Umfang

- Unabhängige Quellcodeprüfung.
- Übergreifende Sicherheitsprüfung.
- Performanceprüfung.
- Browserprüfung.
- Integrationstests.
- Prüfung der vollständigen Versandkette.
- Prüfung der Identitätszusammenführung.
- Prüfung der Tablet-Publikationsauswirkungen.
- Praktische Alpha-Abnahme.
- Dokumentationsprüfung.

### Abschlusskriterium

Alle Abnahmekriterien wurden geprüft und dokumentiert.

Offene Abweichungen sind nachvollziehbar dokumentiert und bewertet.

PRIVACY-16.5 ist ein Prüf- und Abnahmepaket ohne zusätzlichen
funktionalen Umfang.

---

# 13. Verbindliche Abnahmekriterien

## A01 – Berechtigungen

Department-Administratoren, Stationsadministratoren,
Systemadministratoren und fremde Departments werden über Navigation,
Direktaufruf und HTMX geprüft.

Ausschließlich berechtigte Department-Administratoren erhalten die
vorgesehenen Daten und Aktionen.

## A02 – Bestandsübersicht

Verknüpfte, unverknüpfte, abgelehnte und historisch zusammengeführte
Personen werden dargestellt und gefiltert.

Kennzahlen und Treffer stimmen überein.

Ablehnungen erscheinen nicht als fehlende Antworten.

## A03 – Gemischter Einladungsentwurf

Personal, Telefonbuch, manuelle Eingabe und CSV werden kombiniert.

Einträge werden entfernt, ergänzt und verworfen.

Vor der endgültigen Bestätigung entstehen keine dauerhaften Aufnahmen,
Adressänderungen, Verknüpfungen oder Versandaufträge.

## A04 – Massenauswahl

146 gefilterte Personen werden über mehrere Seiten übernommen.

Anschließend werden die Filter verändert.

Die Auswahl bleibt stabil.

100 und 46 Personen lassen sich getrennt bestätigen.

Bei einer Überschreitung der 500er-Grenze erfolgt keine Teilübernahme.

## A05 – CSV und Dubletten

Die bereitgestellte CSV-Vorlage wird importiert.

Geprüft werden:

- Ungültige Zeilen.
- Fehlende Adressen.
- Unbekannte Wachen.
- Doppelte Adressen.
- Bereits vorhandene Personen.
- Abweichende Identitäten.

Zeilenfehler werden verständlich dargestellt.

Es entstehen keine doppelten Versandaufträge.

## A06 – Veraltete Versandvorschau

Eine Versandvorschau wird geöffnet.

Parallel werden E-Mail-Adresse, Veröffentlichung oder Berechtigung
verändert.

Die veraltete Bestätigung wird verworfen.

Es erfolgen keine Teilaufnahme und kein Versand.

## A07 – Entwurfs- und Wiederholschutz

Geprüft werden:

- Doppelklick.
- Zwei parallele Browser-Tabs.
- Abgelaufene Vorschau.
- Sitzungswechsel.
- Abmeldung.
- Entwurfsablauf.

Es entstehen keine doppelten Versandaufträge, keine Fremdzugriffe
und kein Wiederaufleben bereits entfernter Einträge.

## A08 – Versandfehler und Deaktivierung

Geprüft werden:

- Deaktivierung des Portals.
- Laufender Versand.
- Fehlgeschlagener Versand.
- Unklares Versandresultat.
- Erneute Einladung.

Es erfolgt keine unzulässige Freigabe und keine automatische
Versandwiederholung.

## A09 – Datenverknüpfung

Eine unverknüpfte Datenschutzidentität wird mit einem Personaldatensatz
und zwei Telefonbucheinträgen verbunden.

Anschließend wird eine falsche Verbindung korrigiert.

Erwartet werden:

- Eine gemeinsame Bestandszeile.
- Korrekte Verknüpfungen.
- Vollständige Historie.
- Nachvollziehbare Audit-Ereignisse.

## A10 – Duplikate und Zusammenführung

Geprüft werden:

- Duplikate mit bestehender Ablehnung.
- Zwei aktive Personaldatensätze.
- Inzwischen geänderte Identitätsmerkmale.
- Abteilungsübergreifende Zuordnungsversuche.

Bestehende Ablehnungen bleiben wirksam.

Unzulässige und veraltete Zusammenführungen werden blockiert.

## A11 – Mitgliederentscheidungen

Ein Mitglied gibt eine Erklärung ab, aktualisiert sie und widerruft
einzelne sowie sämtliche Einwilligungen.

Status, Nachweise und serverseitige Auswirkungen entsprechen den
bestehenden fachlichen Regeln.

## A12 – Abhängigkeit zum Berichtsempfang

Geprüft werden:

- Zustimmung zum Berichtsempfang vor Wahl der Personalverwaltung.
- Ablehnung der Personalverwaltung.
- Spätere Zustimmung zur Personalverwaltung.
- Kombinierte Einwilligungsblöcke.
- Manipulierte POST-Anfragen.

Es entstehen keine widersprüchlichen Zustimmungen, impliziten
Entscheidungen oder Selbstsperren kombinierter Blöcke.

## A13 – Historische Nachweise

Alte und aktuelle Nachweise werden mit Mitglieds- und
Administratorzugang geprüft.

- TXT-Download funktioniert.
- Historische Datenschutzinformationen bleiben verfügbar.
- Mitglieder erhalten kein kanonisches JSON.
- Direkte JSON-Download-Anfragen werden verhindert.
- Administrative Exporte bleiben verfügbar.
- Bestehende Prüfsummen bleiben unverändert.

## A14 – Bedienbarkeit

Geprüft werden:

- Tastaturnavigation.
- Lange Texte.
- Mobile Darstellung.
- Neuladen.
- Zurücknavigation.
- HTMX-Ausfall.
- Betrieb ohne JavaScript.

Alle Kernabläufe bleiben nutzbar.

Es entstehen keine zusätzlichen sensiblen Inhalte in der
Browserhistorie durch HTMX.

## A15 – Regression und Performance

Bestehende Regressionen werden für folgende Bereiche ausgeführt:

- Einladungsversand.
- Portalzugang.
- Identitätsabgleich.
- Entscheidungserfassung.
- Nachweisführung.
- Aufbewahrung.
- Recovery.
- Veröffentlichung.
- Tablet-Datenbereitstellung.

Die bestehenden fachlichen Verträge bleiben unverändert.

Abfragebudgets und Messwerte werden dokumentiert.

---

# 14. Test- und Entwicklungsstrategie

Jedes Implementierungspaket erhält ein unabhängiges Quellcode-Review.

Lokale Tests werden seriell über `firedash-test` mit isolierten
Datenbanken durchgeführt.

Je Implementierungspaket werden ausschließlich die betroffenen
Regressionstests und erforderlichen statischen Prüfungen ausgeführt.

Die vollständige lokale Testsuite ist nur bei konkretem technischem
Bedarf erforderlich.

Die vollständige Regression bleibt Aufgabe der Hosted CI.

Je nach betroffenem Bereich sind folgende Prüfungen durchzuführen:

- Ruff Lint.
- Ruff Format.
- mypy.
- Bandit.
- Django System Checks.
- Migration Drift.
- Bestehende Query-Budget-Tests.
- Relevante Sicherheitsregressionen.
- `git diff --check`.

Bestehende Sicherheits- und Performanceprüfungen dürfen nicht zur
Erreichung eines erfolgreichen Testergebnisses abgeschwächt werden.

---

# 15. Praktische Alpha-Abnahme

Nach erfolgreichem Abschluss der vier Implementierungspakete,
unabhängigem Quellcode-Review und grüner Hosted CI erfolgt ein
gemeinsames Alpha-Deployment.

Die praktische Abnahme verwendet:

- Den Proxmox-Testserver.
- Synthetische Personen.
- Kontrollierte Testpostfächer.
- Bestehende Fake-iPad-Installation.
- Bestehende Testkonfiguration des Mailproviders.

Mindestens ein vollständiger Ablauf ist praktisch zu prüfen:

1. Leeren Einladungsentwurf öffnen.
2. Personen aus mehreren Quellen aufnehmen.
3. Fehlende E-Mail-Adressen ergänzen.
4. Duplikate und Konflikte bearbeiten.
5. Einladungsvorschau prüfen.
6. Einladung versenden.
7. Einladung im Testpostfach empfangen.
8. Magic Link anfordern.
9. Mitgliederportal öffnen.
10. Einwilligungen und Ablehnungen erfassen.
11. Nachweise prüfen.
12. Datenschutzverwaltung kontrollieren.
13. Auswirkungen auf die Tablet-Publikation prüfen.
14. Einwilligung widerrufen.
15. Aktualisierte Tablet-Publikation mit Fake-iPad prüfen.
16. Historische Nachweise erneut kontrollieren.

## 15.1 Browser- und Darstellungsprüfung

Die Administration wird mindestens bei folgenden Auflösungen geprüft:

- 1440 × 900.
- 1024 × 768.
- 768 × 1024.

Das Mitgliederportal wird zusätzlich bei folgenden Größen geprüft:

- 390 × 844.
- 320 CSS-Pixel Breite.

Für jeden Prüffall sind Ergebnis, Commit und offene Abweichungen
festzuhalten.

Ein ausgelassener Test bleibt als offen gekennzeichnet.

---

# 16. Dokumentation

Die bestehende Dokumentation wird im Rahmen der jeweiligen
Implementierungspakete aktualisiert.

Mindestens zu berücksichtigen sind:

- Architektur.
- Administratorhandbuch.
- Datenschutzdomäne.
- Betriebshandbuch, soweit betroffen.
- Alpha-Abnahme.
- UI-Styleguide hinsichtlich der genehmigten Unternavigation.

Die Dokumentation muss insbesondere unterscheiden zwischen:

- Vorbereitung einer Einladung.
- Dauerhafter Aufnahme einer Datenschutzidentität.
- Versand einer Einladung.
- Tatsächlicher Zustellung.
- Portalzugang.
- Abgabe einer Erklärung.
- Wirksamkeit einer Einwilligung.
- Verknüpfung von Datensätzen.
- Zusammenführung von Datenschutzidentitäten.

---

# 17. Freigabekriterien

PRIVACY-16 gilt als technisch abgeschlossen, wenn:

- Alle vier Implementierungspakete vollständig umgesetzt wurden.
- Alle verbindlichen Abnahmekriterien erfüllt sind.
- Die unabhängige Quellcodeprüfung abgeschlossen ist.
- Keine offenen blockierenden Sicherheitsbefunde bestehen.
- Die Hosted CI vollständig erfolgreich ist.
- Die Performanceanforderungen eingehalten werden.
- Die praktische Alpha-Abnahme erfolgreich abgeschlossen wurde.
- Die Dokumentation aktualisiert wurde.

Die Produktionsfreigabe bleibt eine gesonderte Entscheidung.

Die bestehenden Voraussetzungen hinsichtlich kompatibler
Swift-Auslieferung, integrierter Alpha-Abnahme, organisatorischer
Bereitschaft, Datenschutzanforderungen und ausdrücklicher Freigabe
durch den Produktverantwortlichen bleiben bestehen.