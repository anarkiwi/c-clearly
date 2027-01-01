FROM ubuntu:26.04 AS deps
ENV DEBIAN_FRONTEND=noninteractive PIP_NO_CACHE_DIR=1 PIP_BREAK_SYSTEM_PACKAGES=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends csmith libcsmith-dev git clang faketime gcc libc6-dev python3 python3-pip \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml .
RUN python3 -c "import tomllib; p=tomllib.load(open('pyproject.toml','rb'))['project']; print('\n'.join(p['dependencies'] + [d for d in p['optional-dependencies']['dev'] if d.startswith('llvm-irbridge')]))" > /tmp/req.txt \
    && pip install -r /tmp/req.txt

FROM deps AS fixtures
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates
COPY tools/hand_sources.sh tools/
RUN tools/hand_sources.sh fixtures

FROM deps AS app
COPY --from=fixtures /src/fixtures/original/ hand/
COPY . .
RUN pip install --no-deps -e .
ENV OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2
