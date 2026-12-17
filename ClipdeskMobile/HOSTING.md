# Hosting Clipdesk Mobile

Clipdesk Mobile runs on a small cloud server and you use it from your phone's browser.

## What the server needs
- Docker (any host that can run a Docker container)
- At least 2 GB of memory (it runs a real browser) and about 10 GB of disk
- A persistent disk or folder mounted at `/data` (this keeps your saved logins and history)
- HTTPS. Use a host that gives you an https:// address, or put a tunnel or proxy in front.
  Do not sign in over plain http.

## Quick version (any Linux server with Docker)
1. Copy this whole folder to the server.
2. `cp .env.example .env` and edit `.env`: set `APP_PASSWORD` to a long password (8+ characters).
3. `docker compose up -d --build`
4. Open the https:// address of your server on your phone and sign in.

## First use
1. Sign in with APP_PASSWORD.
2. Tap "Log in to MonsterLab". A live view of the server's browser opens. Tap the fields, type with the box at the bottom, then tap "I'm logged in".
   Tip: if Discord's robot check keeps looping, log in with Google or email instead, or import the
   `monsterlab_auth.json` file from the desktop Clipdesk (Connections > Import a MonsterLab login file).
3. Pick "Paste links" (always works) or "Find by username" (needs Instagram to allow the server).
4. On your phone, use Share > Add to Home Screen to get an app icon.

## Good to know
- Sends run on the server, so you can close the page while a run is going.
- Keep the `data` folder private. It holds your saved logins. Back it up if you want to keep them.
- "Find by username" reads Instagram from a data-center address. Instagram often blocks that. If it does, use "Paste links".

## Railway (no server skills needed)
1. Put these files in a private GitHub repository (upload the files themselves, so `Dockerfile` sits at the top level).
2. Railway > New Project > Deploy from GitHub repo > pick the repo. It builds from the Dockerfile.
3. In the service's Variables, add `APP_PASSWORD` (a long password).
4. Add a Volume to the service and mount it at `/data`.
5. In Settings > Networking, generate a public domain. Open that https:// address on your phone.
Railway's free plan is too small for the browser. Use a paid plan.
