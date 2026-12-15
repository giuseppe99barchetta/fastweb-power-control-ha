FROM alpine:3.22

RUN apk add --no-cache nodejs chromium \
    && adduser -D fastweb

COPY fastweb_browser_session.mjs server.mjs /app/

ENV FASTWEB_BROWSER_CONTAINER=1
USER fastweb
CMD ["node", "/app/server.mjs"]
