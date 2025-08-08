# Frontegg User Bulk Delete

Bulk delete Frontegg users based on email domain filtering.

## Setup

```bash
pip install requests python-dotenv
cp .env.example .env  # Edit with your credentials
```

## Configuration

Edit `.env`:
- `ALLOWED_DOMAINS` - Keep users with these domains, delete all others
- `EXCEPTION_EMAILS` - Never delete these specific emails

## Usage

```bash
# Dry run (see what would be deleted)
python app.py

# Actually delete users (requires confirmation)
python app.py --execute

# Override domains from command line
python app.py --domains company.com --exceptions admin@test.com
```

## Examples

Delete all @frontegg.com users except roy.daniel@frontegg.com:
```
ALLOWED_DOMAINS=company.com,example.com  # Don't include frontegg.com
EXCEPTION_EMAILS=roy.daniel@frontegg.com
```

## Safety

- Defaults to dry-run mode
- Requires double confirmation for deletion
- Logs all actions to `deletion_report.log`