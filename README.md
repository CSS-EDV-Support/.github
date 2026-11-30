<p align="center">
  <img src="logo.png" alt="CSS EDV Support / MesoXPO" width="128">
</p>

# MesoXPO Organisation - Gemeinsame GitHub-Ressourcen

Dieses Repository enthält gemeinsame GitHub Actions, Workflow-Templates und Konfiguration fuer alle Repositories der MesoXPO-Organisation.

## Composite Actions

### `actions/publish-bookstack`

Publiziert eine `README.md` als BookStack-Buch mit Upsert-Strategie (erstellen oder aktualisieren).

**Features:**
- README wird anhand von H2-Headings in einzelne BookStack-Seiten aufgeteilt
- Buch-Metadaten (Beschreibung, Tags) werden automatisch aus dem Intro extrah
- Optionaler Upload von Bruno API-Test-Collections als Dateianhang
- Erzeugt immer ein Portable-ZIP-Artefakt (auch ohne Upload)

**Verwendung:**

```yaml
- uses: CSS-EDV-Support/.github/actions/publish-bookstack@main
  with:
    book-name: 'MESO API'
    product-tag: 'MESO WebAPI'
    bookstack-url: ${{ secrets.BOOKSTACK_URL }}
    bookstack-token-id: ${{ secrets.BOOKSTACK_TOKEN_ID }}
    bookstack-token-secret: ${{ secrets.BOOKSTACK_TOKEN_SECRET }}
```

**Alle Inputs:**

| Input | Pflicht | Default | Beschreibung |
|-------|---------|---------|--------------|
| `readme-path` | Nein | `README.md` | Pfad zur README-Datei |
| `book-name` | Nein | aus H1 | Buch-Name in BookStack |
| `product-tag` | Nein | = book-name | Product-Tag fuer Metadaten |
| `instance-id` | Nein | abgeleitet | Instance-ID im Portable ZIP |
| `upload` | Nein | `true` | Direkt zu BookStack publizieren |
| `collection-dir` | Nein | leer | Pfad zu Bruno-Collection |
| `collection-name` | Nein | automatisch | Anzeigename des Attachments |
| `collection-target-page` | Nein | automatisch | Zielseite fuer das Attachment |
| `page-target` | Nein | leer | Einzelseiten-Modus: `book:<id>` oder `chapter:<id>` |
| `bookstack-url` | Ja | - | BookStack-Instanz-URL |
| `bookstack-token-id` | Ja | - | API-Token-ID |
| `bookstack-token-secret` | Ja | - | API-Token-Secret |

#### Einzelseiten-Modus

Mit `page-target` veröffentlicht die Action genau eine Markdown-Datei als eine Seite in einem bestehenden BookStack-Buch oder -Kapitel, sonst nichts: Bücher und Kapitel werden weder angelegt noch geändert. Das Ziel wird als `book:<id>` (Seite direkt im Buch) oder `chapter:<id>` (Seite im Kapitel) angegeben. Ohne `page-target` (Standard) läuft der Buchmodus wie bisher.

- Der Seitenname stammt aus der ersten H1-Überschrift der Datei, ohne H1 aus dem Dateinamen (ohne Endung). Die H1-Zeile selbst gehört nicht zum Seiteninhalt; der gesamte Rest der Datei wird zum Inhalt der einen Seite.
- Gibt es im Ziel bereits eine Seite mit diesem Namen, wird sie aktualisiert, sonst neu angelegt.
- Es wird keine ZIP-Datei erzeugt: Der Schritt `Upload ZIP artifact` entfällt, der Output `zip-path` bleibt leer.
- Sortierung und Tags der Seite werden nicht geändert.
- Es wird nie gelöscht.

Pro Aufruf wird eine Seite veröffentlicht; mehrere Seiten entsprechen mehreren Aufrufen der Action, jeweils mit eigenem `readme-path`:

```yaml
- uses: CSS-EDV-Support/.github/actions/publish-bookstack@main
  with:
    readme-path: 'docs/ext/Seite.md'
    page-target: 'book:977'
    bookstack-url: ${{ secrets.BOOKSTACK_URL }}
    bookstack-token-id: ${{ secrets.BOOKSTACK_TOKEN_ID }}
    bookstack-token-secret: ${{ secrets.BOOKSTACK_TOKEN_SECRET }}

- uses: CSS-EDV-Support/.github/actions/publish-bookstack@main
  with:
    readme-path: 'docs/kb/Seite.md'
    page-target: 'chapter:949'
    bookstack-url: ${{ secrets.BOOKSTACK_URL }}
    bookstack-token-id: ${{ secrets.BOOKSTACK_TOKEN_ID }}
    bookstack-token-secret: ${{ secrets.BOOKSTACK_TOKEN_SECRET }}
```

**Hinweise:**
- `page-target` ist unverträglich mit `book-name`, `product-tag`, `instance-id` und `collection-*`; bei dieser Kombination bricht die Action mit einer Fehlermeldung ab.
- `upload` muss auf `'true'` bleiben (Standard), sonst bricht der Schritt mit Fehler ab.
- `<!-- bookstack:ignore -->` und Seitenname 'Inhaltsverzeichnis' sind im Einzelseiten-Modus nicht erlaubt; ignore-below funktioniert wie gewohnt.
- Bekannte Konsequenz: Wird die H1 umbenannt, entsteht eine neue Seite; die alte bleibt stehen und muss von Hand gelöscht werden, weil der Modus nie löscht.

## Workflow-Templates

Unter `workflow-templates/` liegen vorkonfigurierte Workflow-Dateien:

- **`documentation.yml`** - BookStack-Dokumentation publizieren
- **`purge-artifacts.yml`** - Alte Build-Artefakte automatisch bereinigen

Diese Templates erscheinen beim Erstellen neuer Workflows in Repositories der Organisation.

## Verwendung in Repositories

### winlineodataservice (MESO API)

```yaml
- uses: CSS-EDV-Support/.github/actions/publish-bookstack@main
  with:
    book-name: 'MESO API'
    product-tag: 'MESO WebAPI'
    instance-id: 'mesoapi-docs'
    collection-dir: 'ApiTestCollections/MesoAPI'
    collection-name: 'Bruno API Test Collection (MESO WebAPI)'
    collection-target-page: 'API-Dokumentation und Developer Portal'
```

### MesoXPO (Framework)

```yaml
- uses: CSS-EDV-Support/.github/actions/publish-bookstack@main
  with:
    book-name: 'MesoXPO'
    product-tag: 'MesoXPO'
    instance-id: 'mesoxpo-docs'
```

### mesoxpo-business (Business Library)

```yaml
- uses: CSS-EDV-Support/.github/actions/publish-bookstack@main
  with:
    book-name: 'MesoXPO.Business'
    product-tag: 'MesoXPO.Business'
    instance-id: 'mesoxpo-business-docs'
```

## Empfohlene Org-Level Secrets

Folgende Secrets sollten auf Organisations-Ebene konfiguriert werden:

| Secret | Beschreibung |
|--------|--------------|
| `BOOKSTACK_URL` | BookStack-Instanz-URL |
| `BOOKSTACK_TOKEN_ID` | BookStack API-Token-ID |
| `BOOKSTACK_TOKEN_SECRET` | BookStack API-Token-Secret |
