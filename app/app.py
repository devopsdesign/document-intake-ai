"""Document Intake - web app (Cognito sign-in, role-based views).

Roles (Cognito groups), highest wins: owner > reviewer > member.
  - member:   upload a document, see own results
  - reviewer: upload for someone else, review queue, ask questions
  - owner:    everything above, plus user accounts

``?role=...`` in the URL only pre-fills a hint on the login screen. Real
permissions always come from the Cognito group claim in the signed ID token.

Configuration (env vars or st.secrets): AWS_REGION, AWS_ACCESS_KEY_ID,
AWS_SECRET_ACCESS_KEY, INPUT_BUCKET, DYNAMODB_TABLE,
COGNITO_USER_POOL_ID, COGNITO_CLIENT_ID, ASK_FUNCTION.
"""

import base64
import hashlib
import json
import os
import time

import boto3
import streamlit as st
from boto3.dynamodb.conditions import Attr, Key
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

ALLOWED_TYPES = ["jpg", "jpeg", "png"]
POLL_ATTEMPTS = 20
POLL_INTERVAL_SECONDS = 3
ROLES = ("member", "reviewer", "owner")
ROLE_PRECEDENCE = ("owner", "reviewer", "member")


def cfg(name, default=""):
    if os.environ.get(name):
        return os.environ[name]
    try:
        return str(st.secrets[name])
    except Exception:
        return default


APP_NAME, APP_ICON = "Document Intake", "🧾"
st.set_page_config(page_title=APP_NAME, page_icon=APP_ICON, layout="centered")

REGION = cfg("AWS_REGION", "us-east-1")
INPUT_BUCKET = cfg("INPUT_BUCKET")
DDB_TABLE = cfg("DYNAMODB_TABLE")
USER_POOL_ID = cfg("COGNITO_USER_POOL_ID")
CLIENT_ID = cfg("COGNITO_CLIENT_ID")
ASK_FUNCTION = cfg("ASK_FUNCTION", "document-intake-ask")


@st.cache_resource
def aws_clients():
    kwargs = {"region_name": REGION}
    access_key, secret_key = cfg("AWS_ACCESS_KEY_ID"), cfg("AWS_SECRET_ACCESS_KEY")
    if access_key and secret_key:
        kwargs["aws_access_key_id"] = access_key
        kwargs["aws_secret_access_key"] = secret_key
    session = boto3.session.Session(**kwargs)

    # Plain sign-in calls (InitiateAuth / RespondToAuthChallenge) are public
    # Cognito APIs keyed by ClientId/token, not by caller identity - call them
    # unsigned so no IAM permission is required just to log in.
    cognito_public = boto3.client("cognito-idp", region_name=REGION, config=Config(signature_version=UNSIGNED))

    return {
        "s3": session.client("s3"),
        "dynamodb": session.resource("dynamodb"),
        "cognito": session.client("cognito-idp"),  # Admin* calls - needs IAM creds
        "cognito_public": cognito_public,
        # The Lambda may take up to 60 s; one try, so a slow answer is not asked twice.
        "lambda": session.client("lambda", config=Config(read_timeout=70, retries={"max_attempts": 1})),
    }


CLIENTS = aws_clients()
TABLE = CLIENTS["dynamodb"].Table(DDB_TABLE) if DDB_TABLE else None


# --------------------------------------------------------------------------- auth


def _decode_id_token(id_token):
    """Read claims out of the JWT payload without verifying the signature.

    Acceptable here: this token comes from a direct, TLS server-to-server call
    that *this same process* makes to Cognito - it is never received from, or
    forwarded to, an untrusted client. A public API built on top of this
    session would need to verify against Cognito's JWKS instead.
    """
    payload = id_token.split(".")[1]
    padded = payload + "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def _role_of(groups):
    for role in ROLE_PRECEDENCE:
        if role in groups:
            return role
    return "member"


def _complete_login(auth_result, username):
    claims = _decode_id_token(auth_result["IdToken"])
    groups = claims.get("cognito:groups", [])
    st.session_state.auth = {
        "username": username,
        "groups": groups,
        "role": _role_of(groups),
        "access_token": auth_result["AccessToken"],
    }
    st.session_state.pop("challenge", None)
    st.rerun()


def _login_form():
    hint = st.query_params.get("role", "member")
    if hint not in ROLES:
        hint = "member"
    st.caption(f"Link hint: **{hint}** - your real access always comes from your account's role, not this hint.")

    with st.form("login"):
        username = st.text_input("Email")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in")

    if not submitted:
        return
    try:
        resp = CLIENTS["cognito_public"].initiate_auth(
            ClientId=CLIENT_ID,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": username, "PASSWORD": password},
        )
    except (ClientError, BotoCoreError) as exc:
        st.error(f"Sign-in failed: {exc}")
        return

    if resp.get("ChallengeName") == "NEW_PASSWORD_REQUIRED":
        st.session_state.challenge = {"session": resp["Session"], "username": username}
        st.rerun()
        return

    _complete_login(resp["AuthenticationResult"], username)


def _new_password_form():
    st.info("First login for this account - set a permanent password (min 8 characters).")
    with st.form("new_password"):
        new_password = st.text_input("New password", type="password")
        confirm = st.text_input("Confirm new password", type="password")
        submitted = st.form_submit_button("Set password and sign in")

    if not submitted:
        return
    if new_password != confirm:
        st.error("Passwords don't match.")
        return

    challenge = st.session_state.challenge
    try:
        resp = CLIENTS["cognito_public"].respond_to_auth_challenge(
            ClientId=CLIENT_ID,
            ChallengeName="NEW_PASSWORD_REQUIRED",
            Session=challenge["session"],
            ChallengeResponses={"USERNAME": challenge["username"], "NEW_PASSWORD": new_password},
        )
    except (ClientError, BotoCoreError) as exc:
        st.error(f"Could not set password: {exc}")
        return

    _complete_login(resp["AuthenticationResult"], challenge["username"])


def login_screen():
    st.title(f"{APP_ICON} {APP_NAME}")
    st.caption("Sign in to continue")
    if "challenge" in st.session_state:
        _new_password_form()
    else:
        _login_form()


def logout_sidebar(auth):
    with st.sidebar:
        st.write(f"**{auth['username']}**")
        st.caption(f"Role: {auth['role']}")

        with st.expander("Change password"):
            with st.form("change_password"):
                old_pw = st.text_input("Current password", type="password")
                new_pw = st.text_input("New password", type="password")
                confirm_pw = st.text_input("Confirm new password", type="password")
                submitted = st.form_submit_button("Update password")
            if submitted:
                if new_pw != confirm_pw:
                    st.error("New passwords don't match.")
                else:
                    try:
                        CLIENTS["cognito_public"].change_password(
                            PreviousPassword=old_pw, ProposedPassword=new_pw, AccessToken=auth["access_token"]
                        )
                        st.success("Password updated.")
                    except (ClientError, BotoCoreError) as exc:
                        st.error(f"Could not update password: {exc}")

        if st.button("Log out"):
            st.session_state.pop("auth", None)
            st.rerun()


# --------------------------------------------------------------------------- upload + result


def upload_section(auth):
    st.subheader("Submit a document")
    st.warning(
        "Demo: sample documents only. The photo is read by Google Gemini's free tier, where Google "
        "may review it and use it to improve its products. Don't upload real customer or personal data."
    )

    target_user = auth["username"]
    if auth["role"] in ("reviewer", "owner"):
        entered = st.text_input("Uploaded for (email) - leave blank to use your own account")
        target_user = entered.strip() or auth["username"]

    uploaded = st.file_uploader("Choose a JPG or PNG photo", type=ALLOWED_TYPES)
    if uploaded is None:
        return

    data = uploaded.getvalue()
    st.image(data, caption=uploaded.name, use_container_width=True)
    if not st.button("Read document", type="primary"):
        return

    object_key = f"uploads/app/{target_user}/{uploaded.name}"
    try:
        CLIENTS["s3"].put_object(
            Bucket=INPUT_BUCKET, Key=object_key, Body=data, ContentType=uploaded.type or "application/octet-stream"
        )
    except (ClientError, BotoCoreError) as exc:
        st.error(f"Upload failed: {exc}")
        return

    st.success(f"Uploaded for {target_user}. Waiting for the result…")
    _poll_and_render(hashlib.md5(data).hexdigest())


def _poll_and_render(image_id):
    record = None
    status_box = st.empty()
    with st.spinner("Reading…"):
        for attempt in range(1, POLL_ATTEMPTS + 1):
            try:
                resp = TABLE.query(KeyConditionExpression=Key("image_id").eq(image_id), Limit=1)
                if resp.get("Items"):
                    record = resp["Items"][0]
                    break
            except (ClientError, BotoCoreError) as exc:
                status_box.warning(f"Query error: {exc}")
            status_box.info(f"Reading… ({attempt}/{POLL_ATTEMPTS})")
            time.sleep(POLL_INTERVAL_SECONDS)
    status_box.empty()

    if record is None:
        st.warning("Still processing - check back in a minute, or ask a reviewer.")
        return
    _render_result(record)


def _render_document(item):
    """Fields read from the document, and why it needs a person if it does."""
    for reason in item.get("review_reasons") or []:
        st.text(f"• {reason}")
    doc = item.get("document")
    if not doc:
        return
    # st.table / st.text, not st.write: these values were read from a photo, so
    # they must not be rendered as markdown.
    shown = ("doc_type", "business_name", "date", "category", "subtotal", "tax", "total", "currency")
    st.table({"Field": list(shown), "Value": ["—" if doc.get(f) is None else str(doc[f]) for f in shown]})
    if doc.get("items"):
        st.table(
            {
                "Line item": [i.get("description", "") for i in doc["items"]],
                "Amount": ["—" if i.get("amount") is None else str(i["amount"]) for i in doc["items"]],
            }
        )
    if doc.get("reason"):
        st.text(f"AI's reason: {doc['reason']}")


def _render_result(record):
    if record.get("classification") == "document_ok":
        st.success("✅ Read and checked.")
    else:
        st.info("📋 Sent to a person to check.")
    _render_document(record)


def _result_row(item):
    with st.container(border=True):
        st.write(f"**{item.get('image_key')}**")
        st.caption(
            f"{item.get('timestamp')} · via {item.get('channel', 'app')} · {item.get('classification')} · "
            f"review: {item.get('review_status')}"
        )
        _render_document(item)


# --------------------------------------------------------------------------- member view


def my_results_section(auth):
    st.subheader("My results")
    try:
        resp = TABLE.scan(FilterExpression=Attr("uploaded_by").eq(auth["username"]))
    except (ClientError, BotoCoreError) as exc:
        st.error(f"Could not load results: {exc}")
        return

    items = sorted(resp.get("Items", []), key=lambda i: i.get("timestamp", ""), reverse=True)
    if not items:
        st.caption("No submissions yet.")
        return
    for item in items[:20]:
        _result_row(item)


# --------------------------------------------------------------------------- reviewer / owner view


def _require_role(auth, *allowed):
    """Defense-in-depth: the caller in main() already gates on role, but a
    future refactor could accidentally call one of these from the wrong
    branch. Cheap, redundant insurance for the two privileged sections."""
    if auth["role"] not in allowed:
        st.error("You don't have permission to view this.")
        st.stop()


def review_queue_section(auth):
    _require_role(auth, "reviewer", "owner")
    st.subheader("Review queue")
    try:
        # classification never changes once set, so the queue is driven by
        # review_status - otherwise a checked item would never leave it.
        resp = TABLE.scan(
            FilterExpression=Attr("classification").eq("needs_review") & Attr("review_status").eq("pending")
        )
    except (ClientError, BotoCoreError) as exc:
        st.error(f"Could not load the queue: {exc}")
        return

    items = sorted(resp.get("Items", []), key=lambda i: i.get("timestamp", ""))
    if not items:
        st.caption("Nothing pending review.")
        return

    for item in items:
        with st.container(border=True):
            st.write(f"**{item.get('image_key')}**")
            st.caption(f"{item.get('timestamp')} · via {item.get('channel', 'app')}")
            _show_document_image(item)
            _render_document(item)
            if st.button("Mark checked", key=f"checked-{item['image_id']}-{item['timestamp']}"):
                _update_status(item, "checked")


def _show_document_image(item):
    try:
        st.image(CLIENTS["s3"].get_object(Bucket=INPUT_BUCKET, Key=item["image_key"])["Body"].read())
    except (ClientError, BotoCoreError):
        st.caption("Photo not available (uploads are deleted after 7 days).")


def _update_status(item, new_status):
    try:
        TABLE.update_item(
            Key={"image_id": item["image_id"], "timestamp": item["timestamp"]},
            UpdateExpression="SET review_status = :s",
            ExpressionAttributeValues={":s": new_status},
        )
        st.success("Updated.")
        st.rerun()
    except (ClientError, BotoCoreError) as exc:
        st.error(f"Update failed: {exc}")


# --------------------------------------------------------------------------- questions


def ask_section(auth):
    _require_role(auth, "reviewer", "owner")
    st.subheader("Ask about the documents")
    st.caption(
        "Example: how much did we spend on food in March? The AI chooses what to search for; "
        "the totals are added up by code. Your question and the matching rows are sent to Google Gemini."
    )
    with st.form("ask"):
        question = st.text_input("Question", max_chars=300)
        submitted = st.form_submit_button("Ask")
    if not submitted or not question.strip():
        return
    try:
        with st.spinner("Searching…"):
            response = CLIENTS["lambda"].invoke(FunctionName=ASK_FUNCTION, Payload=json.dumps({"question": question}))
        result = json.loads(response["Payload"].read())
    except (ClientError, BotoCoreError, ValueError) as exc:
        st.error(f"Could not ask: {exc}")
        return
    if response.get("FunctionError") or result.get("error"):
        st.error(result.get("error") or "The question took too long or failed. Try again.")
        return

    # st.text / st.table, not st.write: the answer can repeat text read from a photo.
    st.text(result.get("answer") or "The AI searched but gave no answer. The searches are below.")
    if result.get("unverified_numbers"):
        st.warning(
            "This answer has a number that did not come from the searches ("
            + ", ".join(result["unverified_numbers"])
            + "). Check it against the tables below."
        )
    for step in result.get("steps", []):
        filters = ", ".join(f"{k}: {v}" for k, v in step["filters"].items()) or "everything"
        with st.expander(f"Searched {filters} → {step.get('count', 0)} documents", expanded=True):
            if step.get("error"):
                st.text(step["error"])
                continue
            for currency, total in step["totals"].items():
                st.metric(f"Total of {step['added_up']} ({currency})", f"{float(total):,.2f}")
            if step["documents"]:
                st.table(step["documents"])
            if step["not_listed"]:
                st.caption(f"{step['not_listed']} more not listed.")
            if step["without_amount"]:
                st.caption(f"{step['without_amount']} of these have no amount and add nothing to the total.")
    if result.get("pending_review"):
        st.caption(f"Not counted: {result['pending_review']} documents that needed a person's review.")


# --------------------------------------------------------------------------- owner view


def manage_users_section(auth):
    _require_role(auth, "owner")
    st.subheader("Manage users")

    with st.form("create_user"):
        email = st.text_input("New user's email")
        role = st.selectbox("Role", ROLES)
        submitted = st.form_submit_button("Create account")

    if submitted and email:
        try:
            CLIENTS["cognito"].admin_create_user(
                UserPoolId=USER_POOL_ID,
                Username=email,
                UserAttributes=[
                    {"Name": "email", "Value": email},
                    {"Name": "email_verified", "Value": "true"},
                ],
                DesiredDeliveryMediums=["EMAIL"],
            )
            CLIENTS["cognito"].admin_add_user_to_group(UserPoolId=USER_POOL_ID, Username=email, GroupName=role)
            st.success(f"Created {email} as {role}. They'll receive a temporary password by email.")
        except (ClientError, BotoCoreError) as exc:
            st.error(f"Could not create user: {exc}")

    st.divider()
    st.caption("Existing users")
    try:
        users = CLIENTS["cognito"].list_users(UserPoolId=USER_POOL_ID).get("Users", [])
    except (ClientError, BotoCoreError) as exc:
        st.error(f"Could not list users: {exc}")
        return

    rows = []
    for u in users:
        try:
            groups = [
                g["GroupName"]
                for g in CLIENTS["cognito"]
                .admin_list_groups_for_user(UserPoolId=USER_POOL_ID, Username=u["Username"])
                .get("Groups", [])
            ]
        except (ClientError, BotoCoreError):
            groups = ["?"]
        rows.append((u["Username"], groups, u["UserStatus"]))

    owner_count = sum(1 for _, groups, _ in rows if "owner" in groups)

    for username, groups, status in rows:
        c1, c2 = st.columns([4, 1])
        c1.write(f"**{username}** — {', '.join(groups) or 'no group'} — {status}")

        is_self = username == auth["username"]
        is_last_owner = "owner" in groups and owner_count <= 1
        if is_self or is_last_owner:
            c2.caption("can't delete self" if is_self else "last owner")
            continue

        if c2.button("Delete", key=f"delete-user-{username}"):
            try:
                CLIENTS["cognito"].admin_delete_user(UserPoolId=USER_POOL_ID, Username=username)
                st.success(f"Deleted {username}.")
                st.rerun()
            except (ClientError, BotoCoreError) as exc:
                st.error(f"Could not delete {username}: {exc}")


# --------------------------------------------------------------------------- main


missing = [
    name
    for name, value in {
        "INPUT_BUCKET": INPUT_BUCKET,
        "DYNAMODB_TABLE": DDB_TABLE,
        "COGNITO_USER_POOL_ID": USER_POOL_ID,
        "COGNITO_CLIENT_ID": CLIENT_ID,
    }.items()
    if not value
]
if missing:
    st.error("Missing configuration: " + ", ".join(missing))
    st.caption("Set these in the Streamlit **Secrets** panel (or as environment variables locally).")
    st.stop()

if "auth" not in st.session_state:
    login_screen()
    st.stop()

auth = st.session_state.auth
logout_sidebar(auth)

st.title(f"{APP_ICON} {APP_NAME}")
st.caption(f"Signed in as {auth['username']} · role: {auth['role']}")

upload_section(auth)
st.divider()

if auth["role"] == "member":
    my_results_section(auth)
else:
    review_queue_section(auth)
    st.divider()
    ask_section(auth)
if auth["role"] == "owner":
    st.divider()
    manage_users_section(auth)
