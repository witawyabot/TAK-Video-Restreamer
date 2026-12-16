# Running TAK Video Restreamer in Docker

This build needs only Docker. It works with Docker Desktop (Windows, Mac) and Docker on Linux,
on Intel/AMD, 64-bit ARM and 32-bit ARM (armv7) machines.

## Start

```
git clone https://github.com/witawyabot/TAK-Video-Restreamer.git
cd TAK-Video-Restreamer
docker compose -f docker-compose.standalone.yml up -d --build
```

The first build downloads what it needs and takes a few minutes. Then open `https://<this machine>:3000`
and sign in as `admin` / `changeme`. You are asked to choose your own password first. The browser warns
about the certificate because the restreamer made it itself.

Without compose:

```
docker build -f Dockerfile.standalone -t tak-video-restreamer:standalone .
docker run -d --name tak-video-restreamer --restart unless-stopped -v tak-data:/opt/app/data -p 3000:3000 -p 8554:8554 -p 8555:8555 -p 8888:8888 -p 8890:8890/udp -p 1935:1935 -p 8087:8087 -p 8087:8087/udp -p 8000-8001:8000-8001/udp tak-video-restreamer:standalone
```

In Portainer or similar, use this repository as the source and `docker-compose.standalone.yml` as the compose file.

## Ports

| Port | Used for |
| --- | --- |
| 3000 | Web page (HTTPS). Set `WEB_PORT` to use another one |
| 8554, 8555 | RTSP, RTSPS |
| 8000-8001 UDP | RTSP over UDP |
| 8890 UDP | SRT |
| 1935 | RTMP |
| 8888 | HLS |
| 8087 TCP and UDP | CoT |

Anyone who can reach the video ports can watch, send or replace feeds without signing in. Use a VPN,
a trusted network or a firewall, and don't put these ports on the internet.

A feed sent as plain UDP needs its port in the compose file too. There is an example line for it.

## Settings, recordings and updates

Everything is kept in one Docker volume (`data`), also when the container is replaced.

| To | Run |
| --- | --- |
| Update | `git pull`, then the start command again |
| Stop | `docker compose -f docker-compose.standalone.yml down` |
| See messages | `docker compose -f docker-compose.standalone.yml logs -f` |
| **Delete everything, recordings included** | `docker compose -f docker-compose.standalone.yml down -v` |

`TZ` sets the time zone, for example `TZ=America/New_York`.

## What this build can't do

It has no access to the machine's own network adapters, so these need the full Linux setup
([INSTALL-LINUX.md](INSTALL-LINUX.md)):

- receiving multicast feeds
- the VPN page

With Docker Desktop all visitors can appear to come from one address. "Only accept CoT from these
addresses" then can't tell senders apart, and several wrong passwords make everyone wait a moment.
