# Third-Party Notices

RCS-Web is distributed under the GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later). It also uses or distributes
third-party software. This file lists the main components and their upstream
licenses. It is not a substitute for the license text shipped by each project.

## Runtime components

| Component | License | Upstream |
|---|---|---|
| openTCS | MIT | https://github.com/opentcs/opentcs |
| Eclipse Mosquitto | EPL-2.0 / EDL-1.0 | https://github.com/eclipse-mosquitto/mosquitto |
| PostgreSQL | PostgreSQL License | https://www.postgresql.org/about/licence/ |
| nginx | BSD-2-Clause | https://nginx.org/LICENSE |
| MinIO (community edition) | AGPL-3.0 | https://github.com/minio/minio |
| Vue 3 | MIT | https://github.com/vuejs/core |
| Naive UI | MIT | https://github.com/tusen-ai/naive-ui |
| Lucide | ISC | https://github.com/lucide-icons/lucide |
| Inter | OFL-1.1 | https://github.com/rsms/inter |
| JetBrains Mono | OFL-1.1 | https://github.com/JetBrains/JetBrainsMono |
| Noto Sans SC | OFL-1.1 | https://github.com/notofonts/noto-cjk |
| FastAPI | MIT | https://github.com/fastapi/fastapi |
| SQLAlchemy | MIT | https://github.com/sqlalchemy/sqlalchemy |
| Pydantic | MIT | https://github.com/pydantic/pydantic |
| MinIO Python SDK | Apache-2.0 | https://github.com/minio/minio-py |
| Pillow | MIT-CMU | https://github.com/python-pillow/Pillow |
| paho-mqtt | EPL-2.0 OR BSD-3-Clause | https://github.com/eclipse-paho/paho.mqtt.python |
| Uvicorn | BSD-3-Clause | https://github.com/encode/uvicorn |
| asyncpg | Apache-2.0 | https://github.com/MagicStack/asyncpg |
| Alembic | MIT | https://github.com/sqlalchemy/alembic |
| HTTPX | BSD-3-Clause | https://github.com/encode/httpx |
| Authlib | BSD-3-Clause | https://github.com/authlib/authlib |
| PyJWT | MIT | https://github.com/jpadilla/pyjwt |
| argon2-cffi | MIT | https://github.com/hynek/argon2-cffi |
| structlog | MIT OR Apache-2.0 | https://github.com/hynek/structlog |
| orjson | MPL-2.0 AND (Apache-2.0 OR MIT) | https://github.com/ijl/orjson |
| prometheus-fastapi-instrumentator | ISC | https://github.com/trallnag/prometheus-fastapi-instrumentator |
| python-multipart | Apache-2.0 | https://github.com/Kludex/python-multipart |

The container images also contain their base operating system and image-specific
components, which are distributed under their respective licenses.

## Build and development tools

Vite, TypeScript, Playwright, pytest, ruff and other development-only tools are
used to build and test RCS-Web and are not part of the runtime license grant.
They remain under their respective upstream licenses.

## Distribution notes

- **openTCS** is used as the scheduling kernel. If a binary or container image
  containing openTCS is redistributed, keep the upstream copyright and MIT
  license notice with that distribution. If the kernel is modified, do not
  describe the distributed copy as unmodified.
- **MinIO** community edition is licensed under AGPL-3.0. If a packaged image
  is redistributed, review the AGPL-3.0 obligations, including providing the
  corresponding source and license notices. Running MinIO as an unmodified
  service may have different obligations from redistributing its image.
- **Eclipse Mosquitto** is distributed under EPL-2.0 / EDL-1.0. Keep the
  upstream license and notice files when redistributing its image.
- For MIT, BSD, ISC and OFL components, retain the upstream copyright and
  permission notices in copies or substantial portions of the distribution.
- Dependency versions are pinned by `web/package.json`, `web/pnpm-lock.yaml`,
  `backend/pyproject.toml` and the container image tags in `deploy/docker`.
  Regenerate this notice when dependencies change.

## License texts

Full license texts are available from the upstream links above and from the
installed package metadata. The AGPL-3.0-or-later license for RCS-Web itself is in
[`LICENSE`](LICENSE).

## API specification

The YAML files in `vendor/openapi-v1/` are the unmodified [openTCS Web API v1 specification](https://github.com/openTCS/opentcs/tree/8c7e0f40c66d070437cc9617eadf8864f7d67145/opentcs-documentation/src/docs/service-web-api-v1)
from release 7.5.0, © The openTCS Authors. The specification is provided under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
