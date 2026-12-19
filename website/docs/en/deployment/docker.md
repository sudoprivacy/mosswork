# Docker deployment

This page is the public deployment entry point. For complete service preparation, first installation, upgrades, backup and recovery steps, read the [enterprise deployment and recovery guide](https://github.com/sudoprivacy/mosswork/tree/main/docker/enterprise).

## Basic flow

```text
Prepare a Linux host
    ↓
Install Docker Engine and Compose
    ↓
Start moss-server
    ↓
Initialize the administrator and models
    ↓
Assign employee resources and connect clients
```

## Deployment checklist

- The server runs on Linux amd64
- Docker Engine and Docker Compose are available
- The company network allows clients to reach the service address
- Model services and credentials are ready
- Data volume, backup and recovery policies are planned

Read the complete deployment and recovery guide before a production deployment.
