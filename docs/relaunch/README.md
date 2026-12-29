# API relaunch handoff

Do not maintain a competing roadmap here. The central relaunch documentation is in [listjet-web/docs/relaunch](https://github.com/DanyVX/listjet-web/tree/main/docs/relaunch).

| Document | Purpose |
|---|---|
| [Start here](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/START_HERE.md) | Execution and handoff entry point |
| [Project context](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/PROJECT_CONTEXT.md) | Architecture/history/paired baseline |
| [Technical audit](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/TECHNICAL_AUDIT.md) | Known code findings and evidence |
| [Roadmap](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/ROADMAP.md) | Task IDs, dependencies, launch gates |
| [Progress](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/PROGRESS.md) | Live checkpoint; update after each task |
| [QA](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/QA.md) | Regression, real 500-item run and multi-user benchmark |
| [Operations](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/OPERATIONS.md) | Infrastructure, migrations, deployment and incident recovery |
| [Commercial](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/COMMERCIAL.md) | Rights, pricing, pilot and sale gates |
| [Decisions](https://github.com/DanyVX/listjet-web/blob/main/docs/relaunch/DECISIONS.md) | Decisions and approvals |

**Backend first priorities:** deterministic baseline, reproduce quota/cancel/worker edge cases, transactional DB contracts paired with web SQL, liveness/leases, compact artifacts, 201/500-item scalability with measured resource/API use. See local AGENTS.md and README.md/SETUP.md. Do not mark completion without tests. No actual production access, credentials, subscription, payment or data rights are implied by this handoff.
