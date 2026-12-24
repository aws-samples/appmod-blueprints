# Debian bookworm from the ECR Public mirror, pinned by digest.
#
# Debian rather than Alpine: this image is published for workshop participants
# to pull, so we redistribute every package in it, and Debian ships the full
# per-package notice texts under /usr/share/doc/*/copyright. Alpine's apk
# database records only a licence identifier per package and no notice texts.
#
# From the ECR Public mirror of the Docker official images rather than
# docker.io: same content, served by AWS, so anonymous pulls are not subject to
# Docker Hub's anonymous pull limit. The @sha256 pin is what makes the base
# reproducible.
#
# Node 26 (Active LTS from 2026-10-28, security support to 2029-04-30) rather
# than the 18 this image used to carry: Node 18 left Maintenance LTS on
# 2025-04-30, so its tag is no longer rebuilt and its digest accumulates
# unpatched advisories for as long as it stays pinned, in the Debian packages
# and in the JavaScript libraries npm bundles alike. OpenSSL is linked into the
# Node binary, so it is not visible to an image scanner either way. A digest pin
# only reproduces the base; it does not keep it patched, so the major has to be
# one that upstream still rebuilds.
FROM public.ecr.aws/docker/library/node:26-bookworm-slim@sha256:4a5807762790d6e489c993634938788d597859e636be4c5219f4f3690119ba2f AS base

# Build-time package manager. Upstream unbundled corepack in Node 25, so it is
# absent from 25 and 26 alike and `corepack enable pnpm` is "not found" on this
# base, although it is still present on 18, 20, 22 and 24. Reinstalling corepack
# rather than installing pnpm directly keeps `packageManager` in package.json the
# one place the pnpm version is declared.
#
# Only the build stages derive from this; the published runtime stage derives
# from `base`, so corepack and pnpm stay out of the image participants pull.
FROM base AS pkgmgr
# Non-interactive build: take the package manager named by `packageManager`
# without the confirmation prompt corepack shows before a first download.
ENV COREPACK_ENABLE_DOWNLOAD_PROMPT=0
# Pinned, and kept current by the corepack custom manager in renovate.json. The
# pin is not cosmetic: corepack carries npm's registry signing keys, and when
# those keys were rotated in early 2025 older corepack versions failed signature
# verification outright.
# renovate: datasource=npm depName=corepack
RUN npm install --global corepack@0.37.0

# Install dependencies only when needed
FROM pkgmgr AS deps
# No libc6-compat here: it exists only to graft glibc symbols onto Alpine's
# musl, and Debian is glibc.
WORKDIR /app

# Install dependencies based on the preferred package manager
COPY package.json yarn.lock* package-lock.json* pnpm-lock.yaml* ./
RUN \
  if [ -f yarn.lock ]; then yarn --frozen-lockfile; \
  elif [ -f package-lock.json ]; then npm ci; \
  elif [ -f pnpm-lock.yaml ]; then corepack enable pnpm && pnpm i --frozen-lockfile; \
  else echo "Lockfile not found." && exit 1; \
  fi


# Rebuild the source code only when needed
FROM pkgmgr AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

# Next.js collects completely anonymous telemetry data about general usage.
# Learn more here: https://nextjs.org/telemetry
# Uncomment the following line in case you want to disable telemetry during the build.
ENV NEXT_TELEMETRY_DISABLED=1

RUN \
  if [ -f yarn.lock ]; then yarn run build; \
  elif [ -f package-lock.json ]; then npm run build; \
  elif [ -f pnpm-lock.yaml ]; then corepack enable pnpm && pnpm run build; \
  else echo "Lockfile not found." && exit 1; \
  fi

# Production image, copy all the files and run next
FROM base AS runner
WORKDIR /app

ENV NODE_ENV=production
# Uncomment the following line in case you want to disable telemetry during runtime.
ENV NEXT_TELEMETRY_DISABLED=1

# Patch CVEs in the base image's Debian packages: the digest pin freezes them at
# the date it was built, and Renovate only moves the pin when upstream rebuilds
# the tag. Only this published stage needs it; the build stages are discarded.
# Error-Mode=any makes a failed index download fail the layer, so an image is
# never published after an upgrade that silently ran against stale or empty indexes.
RUN apt-get -o APT::Update::Error-Mode=any update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*

RUN addgroup --system --gid 1001 nodejs
RUN adduser --system --uid 1001 nextjs

COPY --from=builder /app/public ./public

# Set the correct permission for prerender cache
RUN mkdir .next
RUN chown nextjs:nodejs .next

# Automatically leverage output traces to reduce image size
# https://nextjs.org/docs/advanced-features/output-file-tracing
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs

EXPOSE 8080

ENV PORT=8080

# server.js is created by next build from the standalone output
# https://nextjs.org/docs/pages/api-reference/next-config-js/output
ENV HOSTNAME="0.0.0.0"
CMD ["node", "server.js"]