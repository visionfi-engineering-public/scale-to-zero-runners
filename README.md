# scale-to-zero-runners

Self-hosted GitHub Actions runners on Google Cloud that scale to zero. A small teaching version, not a product.

The [build guide](https://visionfi.dev/engineering/scale-to-zero-runners/build/) explains every file and step. Read the code before you run it.

- **`scheduler/`** runs on one small VM that is always on. Every 30 seconds it compares the job queue with the running VMs. It also hands out registrations, each good for one job, so no other machine holds the GitHub key.
- **`runner/`** is the boot script of the CI machines: Spot VMs split into slots, with a fresh container for every job.
- **`setup.sh`** creates it all in one Google Cloud project.
- **`workflows/`** has two example workflows. They go in `.github/workflows/` in your own repository.

## Set up

Copy these files into the private repository the runners will serve, then:

1. Create an empty Google Cloud project with billing. Turn on the Compute Engine, Secret Manager, IAP and Cloud Storage APIs.
2. `cp config.env.example config.env` and fill it in.
3. `python create-app.py ORG REPO PROJECT`, open <http://localhost:8931>, create the App and install it on the repository.
4. `bash setup.sh`
5. Get both workflows onto main, and run **Demo**.

## Know before you use it

- It serves one private repository. Don't use it for a public one, where strangers can open pull requests.
- Pull requests and pushes to main use separate machines, accounts and caches. Only a push to main can run on a trusted machine.
- The GitHub App's key can change the repository's settings, not only its runners. Guard it like an admin's password.
- It asks GitHub about every active workflow run twice a minute. At around 35 active runs that reaches GitHub's limit of 5,000 requests an hour.
- There is no Docker inside a job, so `services:`, `container:` and `docker build` don't work.
- While the scheduler is down, running jobs continue but no new ones start.
- Spot VMs can disappear. A job on one fails and has to be run again.
- If Google has no Spot capacity, jobs wait until it does.

## Test

```bash
(cd scheduler && python -m unittest)
(cd runner && python -m unittest)
```

## License

[MIT](LICENSE)
