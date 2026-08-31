# A4X CLOUD — Render Ready

## Render
Build command:

`pip install -r requirements.txt`

Start command:

`gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120`

## Project features

- Separate Projects page/list.
- Click a project to open its full file/folder tree.
- Upload files directly into the selected project.
- ZIP files show an **Unzip** action and are extracted safely into that project.
- `⋯ Startup` lets you choose a Python startup file or save a Python command such as `python main.py`.
- Start/Stop/Restart and project-specific live stdout/stderr console.
- Background image is configured with a direct `http://` or `https://` URL in Settings; no background JPG upload is required.
- Admin remains unlimited.

## Important Render limitation

This panel itself runs as one Render web service. Nested projects can run as child processes for development/testing, but Render does not automatically give every nested project its own public URL/port. For true multi-user public hosting, each project needs its own isolated service/container/deployment.

## Environment variables

- `SECRET_KEY` — required in production.
- `ADMIN_USER` — default `admin`.
- `ADMIN_PASS` — set a strong private password.
- `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` — optional, for Google login.
