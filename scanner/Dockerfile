FROM python:3.12-slim

# SAST (semgrep) + secret scanning (gitleaks) + dependency scanning
# (osv-scanner). Repo code is NEVER executed here — scanners only read
# files. Build-time network only; scan containers run --network none
# (osv-scanner is the exception: it must reach api.osv.dev).

RUN pip install --no-cache-dir "semgrep>=1.100,<2"

ARG GITLEAKS_VERSION=8.30.1
RUN apt-get update -qq && apt-get install -y -qq curl ca-certificates tar && \
    curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz" \
      | tar -xz -C /usr/local/bin gitleaks && \
    curl -fsSL "https://github.com/google/osv-scanner/releases/latest/download/osv-scanner_linux_amd64" \
      -o /usr/local/bin/osv-scanner && \
    chmod +x /usr/local/bin/osv-scanner && \
    apt-get purge -y curl && apt-get autoremove -y -qq && rm -rf /var/lib/apt/lists/*

COPY rules.yml /opt/prism-audit/rules.yml
WORKDIR /src
ENTRYPOINT ["/bin/bash"]
