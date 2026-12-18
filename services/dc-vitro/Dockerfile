FROM python:3.11.14-slim

WORKDIR /app

# ssh, to reach the host that has kubectl
RUN apt-get update && apt-get install -y openssh-client && rm -rf /var/lib/apt/lists/*

# Copy and install dependencies from root pyproject.toml
COPY pyproject.toml constraints.txt /app/
RUN pip install --no-cache-dir -c /app/constraints.txt -e /app

# Copy and install shared library
COPY libs/common /app/libs/common
RUN pip install --no-cache-dir -c /app/constraints.txt -e /app/libs/common

# Copy service code
COPY services/dc-vitro /app/services/dc-vitro

# Create non-root user for security
RUN useradd -m -u 1000 opendt && \
    chown -R opendt:opendt /app

USER opendt

# Set working directory to service for proper module resolution
WORKDIR /app/services/dc-vitro

CMD ["python", "-m", "dc_vitro.main"]
