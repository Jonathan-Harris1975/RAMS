# ──────────────────────────────────────────────────────────────────────────
# Repository Automation Management Service — production Docker image
# Runtime includes Python, Git, Node.js 24.x, and npm for target validation.
# ──────────────────────────────────────────────────────────────────────────

FROM node:24.21.0-bookworm-slim@sha256:d6aa754f16b3197301076f047b5def2f02ea1dbbc2ca920407d46d7ec7f87b20 AS node-runtime
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Keep the pinned Node 24 runtime and patched npm release together so the
# production image passes the vulnerability gate and runtime checks. npm
# 11.19.1 still bundles brace-expansion 5.0.9 and undici 6.28.0, which carry
# fixable HIGH advisories, so overlay the patched releases without leaving the
# major ranges npm already declares (minimatch -> brace-expansion ^5,
# node-gyp -> undici ^6; make-fetch-happen -> http-cache-semantics ^4.1.1).
# http-cache-semantics 4.3.0 addresses CVE-2026-93750. The npm runtime step
# overlays every copy (hoisted or nested) and asserts the version
# make-fetch-happen resolves, not just the root. Tar 8 has a different
# stream API; the pinned 8.2.3 release includes the fixes for
# CVE-2026-162048 (8.1.5) and CVE-2026-162092 (8.1.4). Migrate the pinned
# npm call sites explicitly. All replacement tarballs are fetched before the
# tar overlay because npm pack still uses the old tar API until the migration
# patch runs. The verify_npm_archive_runtime.sh smoke test
# exercises the npm pack and local-tgz install path only; it does not validate
# every patched call site.
COPY scripts/migrate_npm_tar8.mjs scripts/verify_npm_archive_runtime.sh /tmp/npm-runtime/
RUN set -eux; \
    npm install --global --no-audit --no-fund npm@11.19.1; \
    test "$(npm --version)" = '11.19.1'; \
    work="$(mktemp -d)"; \
    for spec in 'brace-expansion@5.0.12' 'undici@6.29.1' 'tar@8.2.3' 'http-cache-semantics@4.3.0'; do \
        pkg="${spec%@*}"; \
        version="${spec##*@}"; \
        mkdir -p "$work/$pkg"; \
        npm pack --silent --pack-destination "$work/$pkg" "$spec" >/dev/null; \
        tar -xzf "$work/$pkg/${pkg}-${version}.tgz" -C "$work/$pkg"; \
    done; \
    npm_root="$(npm root -g)/npm/node_modules"; \
    for pkg in brace-expansion undici tar; do \
        rm -rf "${npm_root:?}/${pkg:?}"; \
        mv "$work/$pkg/package" "$npm_root/$pkg"; \
    done; \
    found=0; \
    while IFS= read -r copy; do \
        found=1; \
        rm -rf "${copy:?}"; \
        cp -a "$work/http-cache-semantics/package" "$copy"; \
    done < <(find "$npm_root" \( -type d -o -type l \) -name 'http-cache-semantics' -print); \
    if [ "$found" -eq 0 ]; then \
        mv "$work/http-cache-semantics/package" "$npm_root/http-cache-semantics"; \
        found=1; \
    fi; \
    rm -rf "$work"; \
    test "$found" = '1'; \
    while IFS= read -r copy; do \
        test "$(node -p "require('$copy/package.json').version")" = '4.3.0'; \
    done < <(find "$npm_root" \( -type d -o -type l \) -name 'http-cache-semantics' -print); \
    consumer_dir="$(node -e "process.stdout.write(require('path').dirname(require.resolve('http-cache-semantics', { paths: ['$npm_root/make-fetch-happen'] })))")"; \
    test "$(node -p "require('$consumer_dir/package.json').version")" = '4.3.0'; \
    test "$(node -p "require('$npm_root/brace-expansion/package.json').version")" = '5.0.12'; \
    test "$(node -p "require('$npm_root/undici/package.json').version")" = '6.29.1'; \
    test "$(node -p "require('$npm_root/tar/package.json').version")" = '8.2.3'; \
    while IFS= read -r copy; do \
        test "$(node -p "require('$copy/package.json').version")" = '8.2.3'; \
    done < <(find "$npm_root" \( -type d -o -type l \) -name 'tar' -print); \
    node -e "require('$npm_root/brace-expansion'); require('$npm_root/undici'); require('$consumer_dir')"; \
    node /tmp/npm-runtime/migrate_npm_tar8.mjs "${npm_root%/node_modules}"; \
    npm --version | grep -Fx '11.19.1'; \
    bash /tmp/npm-runtime/verify_npm_archive_runtime.sh

# Debian publishes the fixed source before all architecture binaries. Build the
# signed Debian security source for this image's architecture; do not suppress
# the six HIGH findings in libexpat1 2.5.0-1+deb12u3. Keep the minimum
# security version fixed but resolve the newest signed source so retiring an
# old security source does not permanently break otherwise healthy rebuilds.
FROM python:3.14.8-slim-bookworm@sha256:44e000a07b48bef1517a2b14adc93c17af728ca98858b5e24c6e1b18de1b2ef2 AS expat-security
WORKDIR /security-build
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# hadolint ignore=DL3008,DL3009
RUN printf '%s\n' 'deb-src [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://security.debian.org/debian-security bookworm-security main' > /etc/apt/sources.list.d/expat-security.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends build-essential dpkg-dev \
    && apt-get build-dep -y --no-install-recommends expat \
    && versions="$(apt-cache showsrc expat | awk '$1 == "Version:" {print $2}')" \
    && selected='' \
    && for candidate in $versions; do \
        if dpkg --compare-versions "$candidate" ge '2.5.0-1+deb12u5' && \
            { [ -z "$selected" ] || dpkg --compare-versions "$candidate" gt "$selected"; }; then selected="$candidate"; fi; \
    done \
    && test -n "$selected" \
    && apt-get source --compile "expat=$selected" \
    && test "$(dpkg-deb --field libexpat1_*.deb Version)" = "$selected"

FROM python:3.14.8-slim-bookworm@sha256:44e000a07b48bef1517a2b14adc93c17af728ca98858b5e24c6e1b18de1b2ef2 AS builder

WORKDIR /build

# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml requirements.in requirements-runtime.lock requirements-build.txt ./
COPY repo_mgmt/ ./repo_mgmt/
COPY config/skills/ ./config/skills/

RUN pip install --disable-pip-version-check --no-cache-dir \
        --require-hashes -r requirements-build.txt \
    && pip install --disable-pip-version-check --no-cache-dir \
        --require-hashes --prefix=/install -r requirements-runtime.lock \
    && pip install --disable-pip-version-check --no-cache-dir \
        --no-index --no-deps --no-build-isolation --prefix=/install .


# ── Runtime stage ──────────────────────────────────────────────────────────

FROM python:3.14.8-slim-bookworm@sha256:44e000a07b48bef1517a2b14adc93c17af728ca98858b5e24c6e1b18de1b2ef2 AS runtime

WORKDIR /app

# Git is required for GitPython/live branch operations. ca-certificates keeps
# HTTPS checks and package validation commands from tripping over missing roots.
# Keep the runtime OS patched. Python packaging/bootstrap tooling is removed
# later, after the application has been copied and dependency integrity checked.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=expat-security /security-build/libexpat1_*.deb /tmp/libexpat1-security.deb
RUN set -e; \
    built="$(dpkg-deb --field /tmp/libexpat1-security.deb Version)"; \
    installed="$(dpkg-query -W -f='${Version}' libexpat1 2>/dev/null || true)"; \
    if [ -z "$installed" ] || dpkg --compare-versions "$built" gt "$installed"; then dpkg -i /tmp/libexpat1-security.deb; fi; \
    dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libexpat1)" ge '2.5.0-1+deb12u5' \
    && rm /tmp/libexpat1-security.deb

# Bring in Node.js 24.x and npm without relying on distro packages that may lag
# below the required major version for the SEO/AEO/GEO validation command.
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

COPY --from=builder /install /usr/local
COPY --from=builder /build/repo_mgmt ./repo_mgmt/

# Validate the assembled environment while pip is still available, then remove
# runtime packaging/bootstrap tooling. RAMS does not install packages at runtime.
# This also removes vendored/bootstrap package metadata that image scanners can
# otherwise report as vulnerable even though those packages are not importable
# application dependencies.
RUN python -m pip check \
    && rm -rf \
        /usr/local/lib/python3.14/site-packages/pip \
        /usr/local/lib/python3.14/site-packages/pip-*.dist-info \
        /usr/local/lib/python3.14/site-packages/setuptools \
        /usr/local/lib/python3.14/site-packages/setuptools-*.dist-info \
        /usr/local/lib/python3.14/ensurepip

# Non-root user for normal API operation.
RUN useradd --create-home --shell /bin/bash rms \
    && python --version \
    && git --version \
    && node --version \
    && npm --version \
    && node -e "process.exit(Number(process.versions.node.split('.')[0]) === 24 ? 0 : 1)"

USER rms

# Production non-secret runtime configuration is version-controlled in this image.
# Koyeb should bind only the secrets/sensitive values documented in
# RAMS-KOYEB-PRODUCTION-ENV.txt; service-level non-secret env duplication is not required.
ENV APP_ENV=production \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONHASHSEED=random \
    MALLOC_ARENA_MAX=2 \
    WEB_CONCURRENCY=1 \
    UVICORN_WORKERS=1 \
    UV_THREADPOOL_SIZE=2 \
    NODE_OPTIONS=--max-old-space-size=256 \
    LOG_LEVEL=info

ENV R2_ENDPOINT=https://3fb60a7136e950a7ec74959b45e4635e.r2.cloudflarestorage.com \
    R2_REGION=auto \
    R2_BUCKET_AUDITS=audits \
    R2_PUBLIC_BASE_URL_AUDITS=https://pub-f6b6cfd7d07e46f695d08e4a8dc3bd6b.r2.dev

ENV OPENROUTER_API_BASE=https://openrouter.ai/api/v1 \
    OPENROUTER_HTTP_REFERER=https://jonathan-harris.online \
    OPENROUTER_APP_NAME=RAMS \
    OPENROUTER_PRIMARY_MODEL=openai/gpt-5.6-luna \
    OPENROUTER_SECONDARY_MODEL=openai/gpt-6.1-terra \
    OPENROUTER_TRIAGE_MODEL=openai/gpt-5.6-luna \
    RMS_OPENROUTER_CONNECT_TIMEOUT_SECONDS=5 \
    RMS_OPENROUTER_READ_TIMEOUT_SECONDS=90 \
    OPENROUTER_MODEL_MIGRATION_ENABLED=true \
    RMS_OPENROUTER_SCHEDULED_FLEX_ENABLED=true \
    RMS_OPENROUTER_FLEX_TIMEOUT_SECONDS=240 \
    RMS_OPENROUTER_WRITE_TIMEOUT_SECONDS=30 \
    RMS_OPENROUTER_POOL_TIMEOUT_SECONDS=5 \
    RMS_OPENROUTER_MAX_CONNECTIONS=2 \
    RMS_OPENROUTER_MAX_KEEPALIVE_CONNECTIONS=1 \
    RMS_OPENROUTER_KEEPALIVE_EXPIRY_SECONDS=30 \
    RMS_OPENROUTER_MAX_RETRIES=0 \
    RMS_OPENROUTER_RETRY_BASE_SECONDS=1 \
    RMS_OPENROUTER_RETRY_MAX_SECONDS=8 \
    RMS_OPENROUTER_PROVIDER_SORT=price \
    RMS_OPENROUTER_ALLOW_FALLBACKS=true \
    RMS_OPENROUTER_DATA_COLLECTION=deny \
    RMS_PRIMARY_MAX_TOKENS=6144 \
    RMS_SECONDARY_MAX_TOKENS=3072 \
    RMS_TRIAGE_MAX_TOKENS=128 \
    RMS_PRIMARY_TEMPERATURE=0 \
    RMS_TRIAGE_TEMPERATURE=0 \
    RMS_TOP_P=0.9 \
    RMS_OPENROUTER_LOG_USAGE=true \
    RMS_OPENROUTER_LOG_COST=true \
    RMS_OPENROUTER_LOG_PROMPTS=false \
    RMS_CONTEXT_PRIMARY_PROVIDER=leanctx \
    RMS_CONTEXT_FALLBACK_PROVIDERS=context_gateway,headroom,openrouter,deterministic,direct \
    RMS_CONTEXT_LOCAL_MAX_CHARS=120000 \
    RMS_SELF_IMPROVEMENT_ENABLED=true \
    RMS_SELF_IMPROVEMENT_MAX_LOOPS=3 \
    RMS_SELF_IMPROVEMENT_CONFIDENCE=85 \
    RMS_ENGINEERING_COUNCIL_ENABLED=true \
    RMS_ENGINEERING_COUNCIL_ARCHITECT_MODEL=openai/gpt-6.1-terra \
    RMS_ENGINEERING_COUNCIL_SPECIALIST_MODEL=openai/gpt-5.6-luna \
    RMS_ENGINEERING_COUNCIL_CHAIR_MODEL=openai/gpt-6.1-terra \
    RMS_ENGINEERING_COUNCIL_EXPERT_ENABLED=false \
    RMS_ENGINEERING_COUNCIL_REVIEW_CONFIDENCE=85 \
    RMS_ENGINEERING_COUNCIL_CHAIR_CONFIDENCE=85 \
    RMS_ENGINEERING_COUNCIL_NEAR_THRESHOLD_TOLERANCE_PERCENT=5 \
    RMS_ENGINEERING_COUNCIL_MAX_RUNS=2

ENV RMS_REPO_BOOTSTRAP_ENABLED=true \
    RMS_REPO_BASE_DIR=/tmp/rams-repos \
    RMS_WEBSITE_REPO_BRANCH=main \
    RMS_WEBSITE_REPO_PATH=/tmp/rams-repos/website \
    RMS_AIMS_REPO_BRANCH=main \
    RMS_AIMS_REPO_PATH=/tmp/rams-repos/aims \
    RMS_GITHUB_API_BASE=https://api.github.com \
    RMS_GITHUB_API_TIMEOUT_SECONDS=20 \
    RMS_GITHUB_API_MAX_RETRIES=2 \
    RMS_GIT_CLONE_DEPTH=1 \
    RMS_GIT_TIMEOUT_SECONDS=120 \
    RMS_GIT_OUTPUT_MAX_BYTES=65536

ENV RMS_WEBSITE_VALIDATION_COMMANDS="python3 scripts/inject_partials.py --validate && python3 scripts/sync_redirects.py --check && python3 scripts/check_crawlers.py"
ENV RMS_AIMS_VALIDATION_COMMANDS="npm test && npm run build"

ENV RMS_VALIDATION_TIMEOUT_SECONDS=240 \
    RMS_VALIDATION_OUTPUT_MAX_LINES=120 \
    RMS_VALIDATION_OUTPUT_MAX_BYTES=131072 \
    RMS_MAX_CONCURRENT_PIPELINES=1 \
    RMS_MAX_ISSUES_PER_RUN=1 \
    RMS_MAX_AUDIT_ARTEFACTS=8 \
    RMS_MAX_AUDIT_OBJECT_BYTES=1048576 \
    RMS_MAX_AUDIT_TOTAL_BYTES=4194304 \
    RMS_MAX_CONTEXT_FILES=8 \
    RMS_MAX_CONTEXT_FILE_BYTES=131072 \
    RMS_MAX_CONTEXT_TOTAL_BYTES=524288 \
    RMS_MAX_INDEXED_FILES=20000 \
    RMS_REPORT_MAX_BYTES=4194304 \
    RMS_MIN_FREE_DISK_MB=256 \
    RMS_TEMP_CLEANUP_ENABLED=true \
    RMS_TEMP_MAX_AGE_HOURS=24 \
    RMS_READINESS_CACHE_SECONDS=60 \
    RMS_IDEMPOTENCY_CACHE_SIZE=128 \
    RMS_BUSY_RETRY_AFTER_SECONDS=60 \
    RMS_SHUTDOWN_GRACE_SECONDS=25

ENV RMS_DRY_RUN=false \
    RMS_LIVE_WRITE_ENABLED=true \
    RMS_REPORT_PREFIX=qa-suite/reports \
    RMS_REPORT_DIR=/tmp/rams-reports \
    RMS_QA_BRANCH_PREFIX=rms-qa/ \
    RMS_PUSH_ENABLED=true \
    RMS_CREATE_PR=true \
    RMS_VALIDATE_AFTER_EACH_TASK=true \
    RMS_REVERT_ON_VALIDATION_FAILURE=true \
    RMS_SINGLE_WORKER_MODE=true \
    RMS_DEPLOYMENT_INSTANCE_COUNT=1 \
    RMS_ALLOW_UNAUTHENTICATED_DEV=false \
    RMS_HOST=0.0.0.0 \
    RMS_PORT=8000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import httpx; httpx.get('http://localhost:' + __import__('os').getenv('RMS_PORT', __import__('os').getenv('PORT', '8000')) + '/health').raise_for_status()"

CMD ["rms-api"]
