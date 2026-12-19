# Function - Cron triggered Oracle Ampere VM creation

Uses the Oracle Cloud REST API to create an Ampere (`VM.Standard.A1.Flex`) instance. Because Always Free capacity is frequently exhausted, this runs every minute on **AWS Lambda Event Functions (`.zip`, Python 3.13) + EventBridge Scheduler** until it succeeds — **100% Always Free (\$0.00/month)** with no Docker or ECR required.

Instead of the large `oci` SDK, [`app.py`](app.py) includes a lightweight `OCISigner` built on `cryptography` and `requests`, keeping the deployment package to ~5.6 MB. When the VM is created (`HTTP 2xx`), it can **automatically stop/delete its own EventBridge schedule** using Lambda's built-in `boto3` and send you a notification.

> **Oracle Free Tier note (2026):** Oracle Cloud's Always Free Ampere A1 limit is **2 OCPUs and 12 GB RAM** (1,500 OCPU-hours / 9,000 GB-hours per month) and **200 GB** total combined boot + block volume storage.

> Defaults to region `sa-saopaulo-1`. Set `OCI_REGION` (or `POST_URL`) for another region.

# Environment variables

See [`.env.example`](.env.example) for a template. Most VM values can be copied from the request payload when attempting to create an instance manually in the OCI Console (browser DevTools -> Network tab).

### Required — Oracle Cloud API auth
- `KEY`: Oracle Cloud API private key PEM content. Replace newlines with literal `\n`.
- `KEY_PASSPHRASE`: (optional) Passphrase if your private key PEM is encrypted.
- `KEY_FINGERPRINT` (or legacy `FINGERPRINT`): Oracle Cloud API key fingerprint.
- `TENANCY` (or legacy `TENACY`): Tenancy OCID.
- `OCI_USER` (or legacy `USER`): User OCID.
- `OCI_REGION`: (optional) OCI region identifier, default `sa-saopaulo-1`.
- `POST_URL`: (optional) Explicit API endpoint override (defaults to `https://iaas.<OCI_REGION>.oraclecloud.com/20160918/instances/`).

### Required — VM configuration
- `VM_NAME`: Name of the created instance.
- `VM_SSH`: SSH public key (`ssh-ed25519 ...` or `ssh-rsa ...`).
- `VM_BOOT_IMAGE`: Boot image OCID for your OS and region.
- `VM_SUBNET`: Subnet OCID.
- `VM_COMPARTMENT`: Compartment OCID (often the tenancy OCID for root).
- `VM_DOMAIN`: Availability Domain name (e.g. `AbCd:SA-SAOPAULO-1-AD-1`).
- `VM_CPU_COUNT`: Number of OCPUs (e.g. `2`).
- `VM_MEMORY_GB`: (optional) Memory in GB. Defaults to `VM_CPU_COUNT * 6` (e.g. `12` for 2 OCPUs).
- `VM_BOOT_VOL_SIZE`: (optional) Boot volume size in GB (e.g. `100`). Omit to use the image default (~47 GB). Free tier allows up to 200 GB combined across boot + block volumes.
- `VM_BOOT_VOL_VPUS`: (optional) Boot volume performance VPUs/GB. Omit to use OCI's default (`10`, Balanced).

### Optional — Email notifications (Resend)
- `RESEND_API_KEY`: API key from [Resend](https://resend.com/) (free tier: 100 emails/day, 3,000/month).
- `RESEND_TO`: Recipient email address (comma-separated for multiple).
- `RESEND_FROM`: (optional) Sender address. Defaults to `OCI Cron <onboarding@resend.dev>`.
  > Without a verified custom domain in Resend, `onboarding@resend.dev` can only send to the email address of your Resend account.

### Optional — Telegram notifications
- `TELEGRAM_TOKEN`: Bot token from `@BotFather`.
- `TELEGRAM_CHAT`: Chat ID where notifications are sent (get it via `@userinfobot`).
  > You must start a chat with your bot before it can message you.

### Optional — Auto-stop EventBridge Scheduler on success
- `SCHEDULE_NAME`: Name of your EventBridge schedule (e.g. `oci-cron-schedule`). When set, the Lambda automatically stops the schedule once OCI returns HTTP 2xx.
- `SCHEDULE_GROUP`: (optional) Schedule group name. Defaults to `default`.
- `SCHEDULE_ACTION`: (optional) `delete` (default; only needs `scheduler:DeleteSchedule`) or `disable` (needs `scheduler:GetSchedule`, `scheduler:UpdateSchedule`, and `iam:PassRole` to `scheduler.amazonaws.com`).

# When notifications are sent

Notifications are sent on:
- **HTTP 2xx** (VM created successfully — includes the auto-stop status if `SCHEDULE_NAME` is configured!)
- **Unexpected errors** (e.g., `401 NotAuthenticated`, invalid parameters, unexpected `500` errors, or non-JSON gateway errors)

Routine retry responses are silently ignored:
- `InternalError` with message containing `Out of host capacity`
- `TooManyRequests`
- `LimitExceeded`

# Local development & testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unittest -v test_app
```

To build the AWS Lambda deployment archive locally:

```bash
./build_zip.sh
```

This creates `function.zip` targeting AWS Lambda's Python 3.13 (`x86_64`) runtime.

# AWS setup (\$0.00/month, no ECR)

> **Migrating from an older Docker/ECR setup?** Delete the old container-image Lambda function and the ECR repository to avoid monthly ECR storage charges. Fresh AWS accounts can skip this.

## 1. Create the Python 3.13 `.zip` Lambda Event Function
1. Open **AWS Lambda → Event Functions → Create function → Author from scratch**.
2. Set:
   - **Function name**: e.g. `oci-cron`
   - **Runtime**: `Python 3.13`
   - **Architecture**: `x86_64`
3. Under **Code → Runtime settings**, confirm **Handler** is `app.handler`.
4. Under **Configuration → General configuration**:
   - **Memory**: `256 MB`
   - **Timeout**: `30 sec`
5. Under **Configuration → Environment variables**, add all required OCI/VM variables, your Resend and/or Telegram variables, and `SCHEDULE_NAME=oci-cron-schedule` (for auto-stop).

## 2. Allow the Lambda to auto-stop its schedule
1. Open **Configuration → Permissions** on your Lambda function and click its **Execution role** name (opens IAM).
2. Click **Add permissions → Create inline policy → JSON**, replacing `<REGION>`, `<ACCOUNT_ID>`, and `<SCHEDULE_NAME>` (e.g. `oci-cron-schedule`):
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": "scheduler:DeleteSchedule",
         "Resource": "arn:aws:scheduler:<REGION>:<ACCOUNT_ID>:schedule/default/<SCHEDULE_NAME>"
       }
     ]
   }
   ```
3. Name it (e.g. `oci-cron-auto-stop-schedule`) and click **Create policy**.

## 3. Create a scoped IAM user for GitHub Actions (no upgrade needed)
Because IAM Identity Providers (OIDC) require activating AWS advanced features, [`.github/workflows/deploy.yml`](.github/workflows/deploy.yml) uses a least-privilege **IAM user access key** scoped strictly to updating this one Lambda function.

1. Open **IAM → IAM users → Create user**:
   - **User name**: e.g. `oci-cron-github-deploy`
   - Leave **Provide user access to the AWS Management Console** **unchecked** → **Next**.
2. Click **Next** (skip groups) → **Create user**.
3. Click the new user → **Permissions → Add permissions → Create inline policy → JSON** (replace `<REGION>`, `<ACCOUNT_ID>`, and `<FUNCTION_NAME>`):
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": [
           "lambda:UpdateFunctionCode",
           "lambda:GetFunctionConfiguration"
         ],
         "Resource": "arn:aws:lambda:<REGION>:<ACCOUNT_ID>:function:<FUNCTION_NAME>"
       }
     ]
   }
   ```
4. Name the policy `oci-cron-deploy` → **Create policy**.
5. Open the **Security credentials** tab → **Access keys → Create access key**:
   - Select **Application running outside AWS** → **Next** → **Create access key**.
   - Copy the **Access key** and **Secret access key** (shown only once).

## 4. Configure GitHub Secrets & deploy
In GitHub → **Settings → Secrets and variables → Actions → New repository secret**, add:
- `AWS_ACCESS_KEY_ID`: Access key from Step 3.
- `AWS_SECRET_ACCESS_KEY`: Secret access key from Step 3.
- `AWS_REGION`: The AWS region where your Lambda lives (e.g. `us-east-1` or `sa-east-1`).
- `LAMBDA_FUNCTION_NAME`: Your Lambda function name (e.g. `oci-cron`).

Push to `master` (or click **Actions → Test and Deploy to AWS Lambda → Run workflow**). The workflow runs unit tests, builds `function.zip`, and updates your Lambda automatically.

*(Alternatively, skip Steps 3–4 entirely and upload `function.zip` manually via **Lambda → Code → Upload from → .zip file**.)*

## 5. Test once, then enable the schedule
1. On the Lambda **Test** tab, run a manual invocation with an empty `{}` JSON payload.
2. Confirm the logs show `Response status=500 body={'code': 'InternalError', 'message': 'Out of host capacity.'}` (and **not** `401 NotAuthenticated` or `400 InvalidParameter`).
3. Open **Amazon EventBridge → Schedules → Create schedule**:
   - **Schedule name**: Must match `SCHEDULE_NAME` (e.g. `oci-cron-schedule`)
   - **Schedule group**: `default`
   - **Schedule pattern**: **Recurring** → **Rate-based schedule** → `1 minute`
   - **Flexible time window**: **Off**
   - **Target**: **AWS Lambda Invoke** → select your `oci-cron` function, empty `{}` payload
4. Open **CloudWatch → Log groups → `/aws/lambda/<FUNCTION_NAME>` → Actions → Edit retention settings** and set retention to **7 days**.
5. Once OCI creates your VM, the Lambda automatically deletes the schedule and sends your notification (Resend and/or Telegram) — leaving idle cost at **\$0.00/month**.
