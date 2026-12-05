# Third-party components

OneMCP Local is distributed under the MIT License (see `LICENSE`).
The components below are **not** stored in this repository. They are downloaded
when you build the Docker images or start the services, and each one is
covered by its own license.

| Component | Used for | License | Source |
|---|---|---|---|
| BSL Language Server (v1.0.7) | Static analysis of 1C (BSL) code in `check_1c_code`. The release jar is downloaded when the `mcp_server` image is built and checked against a pinned SHA-256; it is not modified | LGPL-3.0 | https://github.com/1c-syntax/bsl-language-server |
| OpenJDK JRE (Debian `default-jre-headless`) | Runs BSL Language Server inside the `mcp_server` image | GPL-2.0 with Classpath Exception | https://openjdk.org |
| 7-Zip (Debian package `7zip`, installed through `p7zip-full`) | Unpacks archives of 1C platform help inside the `indexing_api` image | LGPL-2.1+ (the Debian build excludes the RAR code, which has the unRAR restriction) | https://www.7-zip.org |
| intfloat/multilingual-e5-small | Text embedding model (default) | MIT | https://huggingface.co/intfloat/multilingual-e5-small |
| Qdrant | Vector database | Apache-2.0 | https://github.com/qdrant/qdrant |
| PostgreSQL | Relational database | PostgreSQL License | https://www.postgresql.org |

Optional tools that the README suggests. They are not part of the default
`docker-compose.yml`, are not distributed with this project, and are installed
or pulled only if you choose to use them:

| Component | Used for | License | Source |
|---|---|---|---|
| Caddy | HTTPS reverse proxy in the "HTTPS via Caddy" recipe (`caddy` Docker image) | Apache-2.0 | https://github.com/caddyserver/caddy |
| mcp-remote | Third-party proxy that connects Claude Desktop to a remote HTTP MCP server (run through `npx`, version pinned in the README) | MIT | https://github.com/punkpeye/mcp-remote |

Python package dependencies are listed in the `requirements.txt` file of each
service, and each package keeps its own license.

## Data that is not included

- **1C:Enterprise platform help** (`shcntx_ru.hbk`) belongs to 1C. It is not
  distributed with this project. Each user loads it from their own platform
  installation.
- **v8std.ru development standards** are downloaded from https://v8std.ru when
  the user asks for it, and stay subject to that site's terms.
- **1C configuration code** (including the Standard Subsystems Library, БСП)
  is not distributed. Indexes are built locally from the user's own
  configuration dumps.
