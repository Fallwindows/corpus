# Local mode only (make local, deploy/local/compose.yaml). Vercel does not use this file.
# CORPUS_LOCAL_MODE=1 at build time selects "local mode" in next.config: /api/* is proxied by the route
# handler to CORPUS_API_URL with X-Worker-Id (and X-Admin for the admin app) taken from the signed
# sign-in cookie, and the output is a standalone server. DEMO_SESSION_SECRET is passed at RUN time only.
FROM node:22-alpine AS build
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
ARG CORPUS_API_URL=http://api:8000
ENV CORPUS_API_URL=${CORPUS_API_URL} CORPUS_LOCAL_MODE=1 NEXT_PUBLIC_SHOW_DEV_WORKERS=0
RUN npx next build

FROM node:22-alpine
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=3000 CORPUS_LOCAL_MODE=1
COPY --from=build /app/.next/standalone ./
COPY --from=build /app/.next/static ./.next/static
COPY --from=build /app/public ./public
USER node
EXPOSE 3000
CMD ["node", "server.js"]
