# A4X CLOUD — WispByte-style Render Build

## Included
- Same original folder structure/UI base
- Google/Gmail OAuth login
- User records saved in persistent `users.json`
- Per-user panel state and per-user uploaded files
- Free users: maximum 2 projects
- Admin email: unlimited projects
- Direct files listed separately
- ZIP files listed separately
- Each ZIP has an Unzip button
- Extracted files remain grouped under that ZIP
- Creating a project from a ZIP requires selecting a startup file
- Startup file is saved in the project configuration
- Fixed global background video controlled by `BACKGROUND_VIDEO_URL`
- Users cannot change the global background URL
- Render Persistent Disk support

## Render environment variables
Set:
- GOOGLE_CLIENT_ID
- GOOGLE_CLIENT_SECRET
- ADMIN_EMAIL
- SECRET_KEY
- BACKGROUND_VIDEO_URL

The persistent disk must be mounted at `/var/data`.


Command console added: main command input + per-project command input. Supports dependency management commands such as pip install <package>, pip uninstall <package>, pip list, and python --version. Arbitrary shell commands are intentionally not enabled.


## Fixed persistence and media
- Render persistent disk is configured at `/var/data`.
- Users, project state, uploaded files, extracted ZIP files and global media settings use that disk.
- A project marked running is remembered and the panel attempts to recover it after the Render web process restarts.
- The Files page keeps separate Direct Files and ZIP Projects sections.
- ZIPs can be unzipped and their files remain grouped under the ZIP.
- Project cards include Entry/Startup setup, File Editor, logs, deploy/start/stop and a dependency command sender.
- Admin Settings includes global background image and video URL fields. Only admin can save them.
