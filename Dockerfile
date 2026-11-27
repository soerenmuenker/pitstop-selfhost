FROM python:3.12-slim

WORKDIR /app

# Installing dependencies before copying the app code means Docker only
# reinstalls them when requirements.txt itself changes, not on every edit.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# --proxy-headers makes uvicorn trust the X-Forwarded-Proto/-For headers
# from whatever sits in front of it (the cloudflared service in
# docker-compose.yml) - needed so request.url.scheme comes out "https" (for
# secure cookies, see auth.set_session_cookie) and the Strava OAuth redirect
# URL is built with the tunnel's public hostname, even though the hop from
# cloudflared to this container is plain http. --forwarded-allow-ips=* is
# safe here because nothing but that trusted sidecar can reach this
# container directly - it isn't published to the internet on its own.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
