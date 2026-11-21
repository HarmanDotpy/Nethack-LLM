FROM python:3.10-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake ninja-build bison flex git libncurses-dev \
    libbz2-dev autoconf automake libtool ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir 'setuptools<70' wheel 'numpy==1.23.5' 'gym==0.23.1' 'pybind11==2.10.4'
ARG NLE_COMMIT=2984b0af0786180c8e79399d486022a5cbca0573
RUN git clone https://github.com/BALROG-ai/nle.git /opt/nle \
    && git -C /opt/nle checkout "$NLE_COMMIT" \
    && git -C /opt/nle submodule update --init --recursive \
    && CMAKE_BUILD_PARALLEL_LEVEL=8 pip install --no-build-isolation --no-deps /opt/nle \
    && python -c 'import nle; assert nle.__version__ == "0.9.0+2984b0a", nle.__version__'
COPY nethack_llm /opt/nethack-llm/nethack_llm
ENV PYTHONPATH=/opt/nethack-llm PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "nethack_llm.game_server"]
