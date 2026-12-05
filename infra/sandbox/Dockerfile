FROM mcr.microsoft.com/powershell:7.5-ubuntu-24.04
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
COPY runner.py /opt/sandbox/runner.py
ENTRYPOINT ["/usr/bin/python3", "-I", "/opt/sandbox/runner.py"]
CMD []
