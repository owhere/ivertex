# CloudrunApp
GCP Deployment Guide
**Architecture:** Cloud Run + Global External Application Load Balancer + Identity-Aware Proxy (IAP) + Microsoft Entra ID SSO

---

## 1. Architecture & Security Overview

To comply with University of University GCP Organization Policies (`run.allowedIngress`, `iam.allowedPolicyMemberDomains`, and `compute.requireSslPolicy`) while keeping monthly costs minimal (~£17–£18/month), follow a **Zero-Trust External Perimeter** pattern:

```text
[Mobile PWA (iOS / Android)]
        │  HTTPS (TLS 1.2+ / HSTS)
        ▼
[Global External Application Load Balancer (EXTERNAL_MANAGED)]
        │  Identity-Aware Proxy (IAP)
        │  ├─ Authenticates via University SSO (Entra ID -> Google Cloud Identity C04lbo2j8)
        │  ├─ Checks roles/iap.httpsResourceAccessor on target group
        │  └─ Injects signed X-Goog-IAP-JWT-Assertion header
        ▼
[Serverless NEG]
        ▼
[Cloud Run Service (--ingress=internal-and-cloud-load-balancing, --no-allow-unauthenticated)]
        └─ Verifies IAP JWT signature & audience claim before serving API/app routes
```

### Key Compliance Controls
* **No Public Cloud Run Endpoint:** `run.allowedIngress` is enforced at `internal-and-cloud-load-balancing`, blocking direct internet access to `*.run.app`.
* **No GCP Project Access for End Users:** End users receive only `roles/iap.httpsResourceAccessor` on the Load Balancer backend service. They cannot view or access the GCP Console or project resources.
* **Domain & Tenant Restriction:** `iam.allowedPolicyMemberDomains` restricts IAM bindings to University's Google Cloud Identity customer ID.
* **Enforced TLS Policy:** Attaches a `MODERN` (or `RESTRICTED`) TLS 1.2+ SSL Policy to satisfy `compute.requireSslPolicy`.

---

## 2. Prerequisites

1. **CLI & Authentication:**
   * [Google Cloud SDK (`gcloud`)](https://cloud.google.com/sdk/docs/install) installed and authenticated (`gcloud auth login`).
   * Docker or Cloud Build configured to push your CloudrunApp container image to **Artifact Registry**.
2. **Required GCP APIs Enabled:**
   * `compute.googleapis.com`
   * `run.googleapis.com`
   * `iap.googleapis.com`
   * `artifactregistry.googleapis.com`
3. **DNS & Custom Domain:**
   * Ability to create a DNS `A` record for your chosen subdomain (e.g., `CloudrunApp-dev.yourdomain.University.domain`) pointing to the reserved Global Static IP address.
4. **Access Group:**
   * An University Google Group (synced from your Entra ID Security Group, e.g., `CloudrunApp-users@University.domain`) containing authorized users.

---

## 3. Environment Configuration (`.env`)

Create a `.env` file in your deployment directory (ensure `.env` is listed in `.gitignore`):

```ini
# --- Project Configuration ---
# Dev example: ox-waddell-CloudrunApp-dev-0 (354827740550)
# Prod example: your-prod-project-id (268000868384)
PROJECT_ID=ox-waddell-CloudrunApp-dev-0
PROJECT_NUMBER=354827740550
REGION=europe-west2

# --- Container Image ---
IMAGE_URI=europe-west2-docker.pkg.dev/ox-waddell-CloudrunApp-dev-0/CloudrunApp-repo/CloudrunApp:latest

# --- Resource Names ---
SERVICE_NAME=CloudrunApp
NEG_NAME=CloudrunApp-neg
BACKEND_NAME=CloudrunApp-backend
URL_MAP_NAME=CloudrunApp-url-map
SSL_POLICY_NAME=CloudrunApp-tls-policy
IP_NAME=CloudrunApp-ip
CERT_NAME=CloudrunApp-cert
PROXY_NAME=CloudrunApp-https-proxy
FWD_RULE_NAME=CloudrunApp-https-rule

# --- Domain & Access Control ---
DOMAIN=CloudrunApp-dev.yourdomain.University.domain
AUTHORIZED_GROUP=CloudrunApp-users@University.domain
SUPPORT_EMAIL=your-team@University.domain
```

Load the variables into your shell before running the commands below:

```bash
set -a
source .env
set +a

gcloud config set project "$PROJECT_ID"
```

---

## 4. Step-by-Step Deployment

### Step 1: Enable Required APIs & Inspect SSL Policy Constraint

```bash
gcloud services enable \
  compute.googleapis.com \
  run.googleapis.com \
  iap.googleapis.com \
  artifactregistry.googleapis.com \
  --project="$PROJECT_ID"

# Check the exact compute.requireSslPolicy rule on your project
gcloud org-policies describe compute.requireSslPolicy \
  --project="$PROJECT_ID" \
  --effective
```

*(Note: If `compute.requireSslPolicy` requires `RESTRICTED` instead of `MODERN`, substitute `--profile=RESTRICTED` in Step 4 below.)*

---

### Step 2: Configure the OAuth Consent Screen (One-Time per Project)

IAP requires an **Internal** OAuth consent screen before it can be enabled on a backend service:

1. Open the [Google Auth Platform Branding page](https://console.cloud.google.com/auth/branding) for `$PROJECT_ID`.
2. Set **App name** to `CloudrunApp` and **User support email** to `$SUPPORT_EMAIL`.
3. Under **Audience**, confirm **User type** is set to **Internal** (restricts login to your University Google Cloud Identity organization `C04lbo2j8`).
4. Save the configuration.

---

### Step 3: Deploy the Cloud Run Service

Deploy Cloud Run with ingress locked strictly to internal and Load Balancer traffic, and unauthenticated public invocations disabled:

```bash
gcloud run deploy "$SERVICE_NAME" \
  --project="$PROJECT_ID" \
  --region="$REGION" \
  --image="$IMAGE_URI" \
  --platform=managed \
  --ingress=internal-and-cloud-load-balancing \
  --no-allow-unauthenticated \
  --port=8080 \
  --min-instances=0 \
  --max-instances=5
```

Create the IAP service identity and grant **only** that service agent permission to invoke Cloud Run:

```bash
# Provision the IAP service agent in your project
gcloud beta services identity create \
  --service=iap.googleapis.com \
  --project="$PROJECT_ID"

# Bind roles/run.invoker strictly to the IAP service agent
gcloud run services add-iam-policy-binding "$SERVICE_NAME" \
  --project="$PROJECT_ID" \
  --region="$REGION" \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" \
  --role="roles/run.invoker"
```

---

### Step 4: Provision the Global External Application Load Balancer

#### 4.1 Reserve a Global Static IPv4 Address
```bash
gcloud compute addresses create "$IP_NAME" \
  --project="$PROJECT_ID" \
  --ip-version=IPV4 \
  --global

STATIC_IP=$(gcloud compute addresses describe "$IP_NAME" \
  --project="$PROJECT_ID" \
  --global \
  --format="value(address)")

echo "Reserved Static IP: $STATIC_IP"
```
> **Action Required:** Create a DNS `A` record mapping `$DOMAIN` $\rightarrow$ `$STATIC_IP` now so Google can validate and provision your SSL certificate.

#### 4.2 Create the Serverless NEG & Backend Service
```bash
gcloud compute network-endpoint-groups create "$NEG_NAME" \
  --project="$PROJECT_ID" \
  --region="$REGION" \
  --network-endpoint-type=serverless \
  --cloud-run-service="$SERVICE_NAME"

gcloud compute backend-services create "$BACKEND_NAME" \
  --project="$PROJECT_ID" \
  --global \
  --load-balancing-scheme=EXTERNAL_MANAGED \
  --protocol=HTTPS

gcloud compute backend-services add-backend "$BACKEND_NAME" \
  --project="$PROJECT_ID" \
  --global \
  --network-endpoint-group="$NEG_NAME" \
  --network-endpoint-group-region="$REGION"
```

#### 4.3 Create URL Map, TLS 1.2+ SSL Policy & Managed SSL Certificate
```bash
gcloud compute url-maps create "$URL_MAP_NAME" \
  --project="$PROJECT_ID" \
  --default-service="$BACKEND_NAME" \
  --global

gcloud compute ssl-policies create "$SSL_POLICY_NAME" \
  --project="$PROJECT_ID" \
  --profile=MODERN \
  --min-tls-version=1.2

gcloud compute ssl-certificates create "$CERT_NAME" \
  --project="$PROJECT_ID" \
  --domains="$DOMAIN" \
  --global
```

#### 4.4 Create Target HTTPS Proxy & Global Forwarding Rule
```bash
gcloud compute target-https-proxies create "$PROXY_NAME" \
  --project="$PROJECT_ID" \
  --url-map="$URL_MAP_NAME" \
  --ssl-certificates="$CERT_NAME" \
  --ssl-policy="$SSL_POLICY_NAME" \
  --global

gcloud compute forwarding-rules create "$FWD_RULE_NAME" \
  --project="$PROJECT_ID" \
  --load-balancing-scheme=EXTERNAL_MANAGED \
  --network-tier=PREMIUM \
  --address="$IP_NAME" \
  --target-https-proxy="$PROXY_NAME" \
  --ports=443 \
  --global
```

---

### Step 5: Enable IAP & Authorize Users

Enable Identity-Aware Proxy on the backend service and grant access to your University group:

```bash
gcloud compute backend-services update "$BACKEND_NAME" \
  --project="$PROJECT_ID" \
  --global \
  --iap=enabled

gcloud iap web add-iam-policy-binding \
  --project="$PROJECT_ID" \
  --resource-type=compute \
  --service="$BACKEND_NAME" \
  --member="group:${AUTHORIZED_GROUP}" \
  --role="roles/iap.httpsResourceAccessor"
```

---

## 5. Application & PWA Hardening Checklist

Before opening CloudrunApp to field users, confirm your application code enforces these safeguards:

1. **Cryptographic IAP JWT Verification (Backend):**
   * Validate the `X-Goog-IAP-JWT-Assertion` header on every backend API request using Google's official Auth library (`google-auth` in Python / `google-auth-library` in Node.js).
   * Verify `iss == "https://cloud.google.com/iap"` and `aud == "/projects/${PROJECT_NUMBER}/global/backendServices/${BACKEND_SERVICE_ID}"`.
2. **Service Worker Cache Exclusions (Frontend PWA):**
   * Configure your Service Worker to **cache only `HTTP 200` responses** (`statuses: [200]`). Never cache `302` login redirects or `401` IAP responses.
   * Bypass Service Worker interception for any URL containing `gcp-iap-mode` or `/_gcp_iap/`.
3. **Mobile Re-Authentication Without Popups (iOS / Android):**
   * Store all field records in **IndexedDB** before attempting network sync.
   * When background sync receives an `HTTP 401` (`X-Goog-IAP-Generated-Response: true`), pause sync, display a **"Session expired — Tap to sign in and sync"** banner, and perform a **same-window redirect** (`window.location.assign('/?gcp-iap-mode=DO_SESSION_REFRESH')`) rather than `window.open()`, which fails inside installed iOS PWAs.
4. **Sign-Out & Shared Device Hygiene:**
   * Provide a **"Sign Out & Clear Local Data"** button that clears IndexedDB/CacheStorage (after warning if unsynced records exist) and redirects to `/?gcp-iap-mode=CLEAR_LOGIN_COOKIE`.
5. **Audit Logging:**
   * In **IAM & Admin > Audit Logs**, enable **Data Read** and **Data Write** logs for **Identity-Aware Proxy API** (`iap.googleapis.com`) so all sign-in and denied access events are recorded.

---

## 6. Post-Deployment Verification

1. **Monitor Managed SSL Certificate Provisioning:**
   Wait until `managed.status` transitions from `PROVISIONING` to `ACTIVE` (typically 15–60 minutes after DNS `A` record propagation):
   ```bash
   gcloud compute ssl-certificates describe "$CERT_NAME" \
     --project="$PROJECT_ID" \
     --global \
     --format="yaml(managed.status, managed.domainStatus)"
   ```
2. **Run the Automated Verification Script:**
   ```bash
   python3 verify_CloudrunApp_deployment.py
   ```
   Confirm `0 FAILED` across all sections.
3. **End-to-End Browser Test:**
   * Open `https://$DOMAIN` in an **Incognito/Private** browser window $\rightarrow$ confirm redirect to University / Microsoft Entra ID SSO login.
   * Attempt to open the raw Cloud Run `*.run.app` URL directly $\rightarrow$ confirm `HTTP 403 / 404` blocked response.
   * Sign in with a test user in `$AUTHORIZED_GROUP` $\rightarrow$ confirm CloudrunApp loads, installs as a PWA on mobile, works offline, and re-authenticates smoothly after session expiry.
