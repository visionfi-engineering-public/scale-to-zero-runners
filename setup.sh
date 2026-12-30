#!/usr/bin/env bash
# Creates everything in one Google Cloud project. Safe to run again after a change.
# Before the first run: copy config.env.example to config.env, and store the GitHub App's key:
#   gcloud secrets create github-app-key --project=PROJECT --data-file=path/to/key.pem
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env
g() { gcloud --quiet --project="$PROJECT" "$@"; }
have() { g "$@" >/dev/null 2>&1; }
ZONE=$REGION-b
GROUPS_=(ci-untrusted ci-trusted)  # any pull request; only code on main
SCHEDULER_SA=ci-scheduler@$PROJECT.iam.gserviceaccount.com

echo "== network: private machines, outbound only"
have compute networks describe ci || g compute networks create ci --subnet-mode=custom
have compute networks subnets describe ci --region="$REGION" \
  || g compute networks subnets create ci --network=ci --region="$REGION" --range=10.10.0.0/24 --enable-private-ip-google-access
have compute routers describe ci --region="$REGION" || g compute routers create ci --network=ci --region="$REGION"
have compute routers nats describe ci --router=ci --region="$REGION" \
  || g compute routers nats create ci --router=ci --region="$REGION" --auto-allocate-nat-external-ips --nat-all-subnet-ip-ranges

echo "== accounts, and a cache each group can only reach its own of"
for a in ci-scheduler "${GROUPS_[@]}"; do
  have iam service-accounts describe "$a@$PROJECT.iam.gserviceaccount.com" || g iam service-accounts create "$a"
done
have iam roles describe ciAutoscaler || g iam roles create ciAutoscaler --title="CI autoscaler" \
  --permissions=compute.instanceGroupManagers.get,compute.instanceGroupManagers.update,compute.instances.delete
for try in 1 2 3 4 5 6; do  # a new account takes a few seconds to be usable
  g projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SCHEDULER_SA" \
    --role="projects/$PROJECT/roles/ciAutoscaler" --condition=None >/dev/null && break
  [ "$try" -lt 6 ]; sleep 10
done
g secrets add-iam-policy-binding github-app-key --member="serviceAccount:$SCHEDULER_SA" \
  --role=roles/secretmanager.secretAccessor >/dev/null

for group in "${GROUPS_[@]}"; do
  bucket=$PROJECT-$group-cache
  have storage buckets describe "gs://$bucket" || g storage buckets create "gs://$bucket" --location="$REGION" \
    --uniform-bucket-level-access --public-access-prevention --soft-delete-duration=0
  echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":14}}]}' > .lifecycle.json
  g storage buckets update "gs://$bucket" --lifecycle-file=.lifecycle.json >/dev/null
  rm .lifecycle.json
  for role in objectViewer objectCreator; do  # read and add, but never replace or delete
    g storage buckets add-iam-policy-binding "gs://$bucket" --role="roles/storage.$role" \
      --member="serviceAccount:$group@$PROJECT.iam.gserviceaccount.com" >/dev/null
  done
done

have compute firewall-rules describe ci-broker || g compute firewall-rules create ci-broker --network=ci \
  --allow=tcp:8080 --source-service-accounts="ci-untrusted@$PROJECT.iam.gserviceaccount.com,ci-trusted@$PROJECT.iam.gserviceaccount.com" --target-service-accounts="$SCHEDULER_SA"
have compute firewall-rules describe ci-iap-ssh || g compute firewall-rules create ci-iap-ssh --network=ci \
  --allow=tcp:22 --source-ranges=35.235.240.0/20

echo "== CI machines: two groups of Spot VMs, starting at zero"
image=(--image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud)
for group in "${GROUPS_[@]}"; do
  template=$group-$(date +%Y%m%d%H%M%S)
  g compute instance-templates create "$template" --machine-type="$MACHINE_TYPE" "${image[@]}" \
    --boot-disk-size=50GB --boot-disk-type=pd-ssd --provisioning-model=SPOT --instance-termination-action=STOP \
    --network=ci --subnet=ci --region="$REGION" --no-address --service-account="$group@$PROJECT.iam.gserviceaccount.com" --scopes=cloud-platform \
    --metadata="tier=${group#ci-},cache-bucket=$PROJECT-$group-cache,slots=$SLOTS,slot-cpus=$SLOT_CPUS,slot-memory=$SLOT_MEMORY,runner-image=$RUNNER_IMAGE,broker=http://ci-scheduler.$ZONE.c.$PROJECT.internal:8080/" \
    --metadata-from-file=startup-script=runner/startup.sh,cache-py=runner/cache.py,job-started=runner/job-started.sh
  if have compute instance-groups managed describe "$group" --region="$REGION"; then
    g compute instance-groups managed set-instance-template "$group" --region="$REGION" --template="$template"
  else
    g compute instance-groups managed create "$group" --region="$REGION" --template="$template" --size=0 \
      --target-distribution-shape=any --instance-redistribution-type=none
  fi
done

echo "== the scheduler: one small VM that is always on"
envfile=.scheduler-env; trap 'rm -f "$envfile"' EXIT
for v in PROJECT REGION REPO APP_ID LABEL MAX_VMS SLOTS IDLE_MINUTES; do echo "$v=${!v}"; done > "$envfile"
files=startup-script=scheduler/startup.sh,scheduler-py=scheduler/scheduler.py,scheduler-env=$envfile
if have compute instances describe ci-scheduler --zone="$ZONE"; then
  g compute instances add-metadata ci-scheduler --zone="$ZONE" --metadata-from-file="$files"
  g compute instances reset ci-scheduler --zone="$ZONE"
else
  g compute instances create ci-scheduler --zone="$ZONE" --machine-type=e2-micro "${image[@]}" --boot-disk-size=10GB \
    --network=ci --subnet=ci --no-address --service-account="$SCHEDULER_SA" --scopes=cloud-platform \
    --metadata-from-file="$files"
fi
echo "Done. In a workflow, use runs-on: $LABEL, or $LABEL-trusted for code on main"
