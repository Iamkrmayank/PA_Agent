# app.py — Gooclaim Prior Auth Agent (demo)
# Run:  streamlit run app.py
# Reqs: streamlit (pip install streamlit)
# Optional: python-dateutil for date parsing (pip install python-dateutil)

import json, uuid, io, copy
from datetime import datetime
from typing import Dict, Any, List, Optional

import streamlit as st

# =========================
# Helpers
# =========================

def _now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def _get(entries: List[Dict[str, Any]], rtype: str) -> Optional[Dict[str, Any]]:
    for e in entries:
        r = e.get("resource", {})
        if r.get("resourceType") == rtype:
            return r
    return None


def _get_all(entries: List[Dict[str, Any]], rtype: str) -> List[Dict[str, Any]]:
    out = []
    for e in entries:
        r = e.get("resource", {})
        if r.get("resourceType") == rtype:
            out.append(r)
    return out


def parse_fhir_bundle(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Extracts Patient, Encounter, Claim, Conditions, Procedures, payer, etc."""
    entries = bundle.get("entry", [])
    patient = _get(entries, "Patient")
    encounter = _get(entries, "Encounter")
    claim = _get(entries, "Claim")
    conditions = _get_all(entries, "Condition")
    procedures = _get_all(entries, "Procedure")

    # payer display in Claim.insurer.display (common in your coding output)
    payer = None
    if claim:
        payer = (claim.get("insurer") or {}).get("display") or (claim.get("insurer") or {}).get("name")

    # services (CPT/HCPCS) from Claim.item[].productOrService.coding[*]
    services = []
    if claim:
        for it in claim.get("item", []):
            pos = it.get("productOrService", {})
            codings = pos.get("coding", [])
            svc = {
                "sequence": it.get("sequence"),
                "servicedDate": it.get("servicedDate"),
                "codes": [],  # list of {system, code, display}
            }
            for c in codings:
                svc["codes"].append({
                    "system": c.get("system"),
                    "code": c.get("code"),
                    "display": c.get("display") or pos.get("text"),
                })
            services.append(svc)

    # diagnoses
    diagnoses = []
    if claim:
        for d in claim.get("diagnosis", []):
            # dereference Condition to get ICD-10
            ref = (d.get("diagnosisReference") or {}).get("reference")
            if ref and ref.startswith("Condition/"):
                cond_id = ref.split("/", 1)[1]
                cond = next((c for c in conditions if c.get("id") == cond_id), None)
                if cond:
                    coding = (cond.get("code") or {}).get("coding", [])
                    if coding:
                        diagnoses.append({
                            "sequence": d.get("sequence"),
                            "code": coding[0].get("code"),
                            "system": coding[0].get("system"),
                            "display": coding[0].get("display"),
                        })
    return {
        "patient": patient,
        "encounter": encounter,
        "claim": claim,
        "conditions": conditions,
        "procedures": procedures,
        "payer": payer,
        "services": services,
        "diagnoses": diagnoses,
    }


# =========================
# Demo Rules Engine (editable)
# =========================
# NOTE: In production, load payer rules from a DB, API, or CSV. Here we hardcode a few.
# - Keys can be CPT or HCPCS codes. Values specify whether PA is required and criteria.

DEFAULT_RULES = {
    "DEFAULT": {
        "CPT": {
            # Common imaging often needs PA; E/M typically does not
            "70551": {"requires": True,  "criteria": ["MRI brain w/o contrast"]},
            "71260": {"requires": True,  "criteria": ["CT chest w/ contrast"]},
            "72148": {"requires": True,  "criteria": ["MRI lumbar spine w/o contrast"]},
            "73721": {"requires": True,  "criteria": ["MRI knee w/o contrast"]},
            "93000": {"requires": False, "criteria": ["ECG"]},
            "99213": {"requires": False, "criteria": ["Established patient E/M"]},
        },
        "HCPCS": {
            "J1885": {"requires": False, "criteria": ["Ketorolac injection"]},
            "E0114": {"requires": True,  "criteria": ["Crutches, underarm"]},
        },
    },
    # Example of payer override
    "Blue Cross Blue Shield": {
        "CPT": {
            "99213": {"requires": False, "criteria": ["Established patient E/M"]},
            # pretend BCBS requires PA for chest CT even outpatient
            "71260": {"requires": True,  "criteria": ["CT chest with contrast"]},
        },
        "HCPCS": {}
    }
}


def code_system_family(system: Optional[str]) -> str:
    if not system:
        return "UNKNOWN"
    s = system.lower()
    if "ama" in s or "cpt" in s:
        return "CPT"
    if "hcpcs" in s or "cms" in s:
        return "HCPCS"
    return "UNKNOWN"


def decide_prior_auth(payer: Optional[str], services: List[Dict[str, Any]], diagnoses: List[Dict[str, Any]], rules: Dict[str, Any]):
    payer_rules = rules.get(payer or "", {})
    if not payer_rules:
        payer_rules = {}
    base_rules = rules.get("DEFAULT", {})

    results = []
    for svc in services:
        row = {"sequence": svc.get("sequence"), "servicedDate": svc.get("servicedDate"), "decisions": []}
        for c in svc.get("codes", []):
            fam = code_system_family(c.get("system"))
            code = (c.get("code") or "").strip()
            # payer override -> fallback to default -> fallback False
            payer_fam = (payer_rules.get(fam) or {})
            base_fam = (base_rules.get(fam) or {})
            rule = payer_fam.get(code) or base_fam.get(code)
            if rule:
                requires = bool(rule.get("requires"))
                criteria = rule.get("criteria", [])
            else:
                requires, criteria = False, ["No explicit rule found"]

            # very simple, optional diagnosis-based hint
            dx_hints = [d.get("display") for d in diagnoses][:3]
            results.append({
                "sequence": row["sequence"],
                "code_family": fam,
                "code": code,
                "display": c.get("display"),
                "requires_pa": requires,
                "criteria": criteria,
                "diagnosis_context": dx_hints,
                "servicedDate": row["servicedDate"],
            })
    return results


# =========================
# Builders
# =========================

def build_preauth_fhir_claim(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Clone the Claim within the bundle and set use='preauthorization'.
    Returns a minimal FHIR Bundle containing Patient/Encounter + preauth Claim."""
    entries = bundle.get("entry", [])
    patient = _get(entries, "Patient")
    encounter = _get(entries, "Encounter")
    claim = _get(entries, "Claim")

    if not claim:
        raise ValueError("No Claim resource present in the input bundle")

    claim2 = copy.deepcopy(claim)
    claim2["id"] = f"preauth-{claim.get('id', str(uuid.uuid4()))}"
    claim2["use"] = "preauthorization"  # R4 allowed values: claim | preauthorization | predetermination
    claim2["created"] = _now_iso()

    # (optional) add note
    ext = claim2.setdefault("extension", [])
    ext.append({
        "url": "urn:gooclaim:priorauth",
        "extension": [
            {"url": "source", "valueString": "Gooclaim Prior Auth Agent (demo)"},
            {"url": "created", "valueString": _now_iso()},
        ],
    })

    out = {
        "resourceType": "Bundle",
        "type": "collection",
        "id": f"bundle-{uuid.uuid4().hex[:8]}",
        "timestamp": _now_iso(),
        "entry": [
            {"resource": patient} if patient else {},
            {"resource": encounter} if encounter else {},
            {"resource": claim2},
        ],
    }
    # prune empty dicts
    out["entry"] = [e for e in out["entry"] if e]
    return out


def build_x12_278_stub(parsed: Dict[str, Any], decisions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A very rough X12-278-shaped JSON for demo/testing only (NOT production)."""
    patient = parsed.get("patient") or {}
    encounter = parsed.get("encounter") or {}
    claim = parsed.get("claim") or {}

    # Basic name/ID pulls
    pat_name = " ".join((patient.get("name", [{}])[0].get("given", [""])[0], patient.get("name", [{}])[0].get("family", ""))).strip() or "Patient"
    pat_id = (patient.get("identifier", [{}])[0]).get("value", "MRN")

    provider_npi = (((claim.get("enterer") or {}).get("identifier")) or {}).get("value") or "NPI"
    payer_name = (claim.get("insurer") or {}).get("display") or "PAYER"

    services = [
        {
            "sequence": d.get("sequence"),
            "code": d.get("code"),
            "code_family": d.get("code_family"),
            "description": d.get("display"),
            "service_date": d.get("servicedDate"),
            "requires_pa": d.get("requires_pa"),
        }
        for d in decisions
    ]

    return {
        "transaction": {
            "id": f"278-{uuid.uuid4().hex[:8]}",
            "created": _now_iso(),
            "purpose": "ReviewRequest",
        },
        "submitter": {"provider_npi": provider_npi},
        "receiver": {"payer_name": payer_name},
        "patient": {"id": pat_id, "name": pat_name},
        "encounter": {"class": ((encounter.get("class") or {}).get("code")), "date": (encounter.get("period") or {}).get("start")},
        "services": services,
        "notes": "Demo-only 278-style payload generated by Gooclaim Prior Auth Agent",
    }


def generate_cover_letter(parsed: Dict[str, Any], decisions: List[Dict[str, Any]]) -> str:
    patient = parsed.get("patient") or {}
    claim = parsed.get("claim") or {}
    payer = parsed.get("payer") or "Payer"
    dx_txt = ", ".join(sorted({f"{d.get('code')} - {d.get('display')}" for d in parsed.get("diagnoses", [])})) or "N/A"
    req_txt = []
    for d in decisions:
        if d.get("requires_pa"):
            req_txt.append(f"{d.get('code_family')} {d.get('code')} — {d.get('display')}")
    req_line = "; ".join(req_txt) or "None"

    pat_name = " ".join((patient.get("name", [{}])[0].get("given", [""])[0], patient.get("name", [{}])[0].get("family", ""))).strip() or "Patient"
    mrn = (patient.get("identifier", [{}])[0]).get("value", "MRN")
    claim_id = claim.get("id", "")

    return f"""
To: {payer} Prior Authorization Department
From: Gooclaim Prior Auth Agent (Demo)
Re: Prior Authorization Request — Patient {pat_name} (MRN: {mrn}) | Claim {claim_id}
Date: {_now_iso()}

Diagnoses:
  {dx_txt}

Requested Services Requiring Prior Auth:
  {req_line}

Clinical Rationale (auto‑generated demo):
  Based on the documented diagnoses and the encounter context, the requested services are
  medically necessary to support evaluation and management. Please refer to attached notes
  and encounter details within the FHIR bundle.

Attachments Included:
  • Problem list / Diagnoses summary
  • Encounter summary (date, ambulatory)
  • Coding justification from the Claim.supportingInfo

Thank you for your prompt review.
"""


# =========================
# Streamlit UI
# =========================

st.set_page_config(page_title="Gooclaim — Prior Auth Agent", page_icon="🧾", layout="wide")
st.title("🧾 Gooclaim — Prior Auth Agent (demo)")
st.caption("Input: FHIR Bundle from Coding Agent → Decide PA → Build FHIR preauth Claim + 278 stub + Cover Letter")

with st.sidebar:
    st.subheader("Rules")
    st.write("Edit or paste payer rules (JSON). 'DEFAULT' applies if payer not listed.")
    rules_text = st.text_area("Payer Rules JSON", value=json.dumps(DEFAULT_RULES, indent=2), height=300)
    try:
        rules = json.loads(rules_text)
        st.success("Rules parsed ✅")
    except Exception as e:
        st.error(f"Rules JSON error: {e}")
        rules = DEFAULT_RULES

    st.divider()
    st.markdown("**Tips**: E/M like 99213 rarely need PA; advanced imaging/DME often do.")

# --- Input Section ---
with st.expander("1) Load FHIR Bundle (from Coding Agent)", expanded=True):
    colA, colB = st.columns([1,1])
    with colA:
        up = st.file_uploader("Upload bundle JSON", type=["json"])        
    with colB:
        raw = st.text_area("…or paste bundle JSON here", height=220)

    # Optional: built-in minimal sample (kept tiny for readability)
    SAMPLE_BUNDLE = {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [
            {"resource": {"resourceType": "Patient", "id": "pat-1", "identifier": [{"system":"urn:mrn","value":"MRN123"}], "name":[{"family":"Doe","given":["John"]}], "gender":"male", "birthDate":"1985-06-15"}},
            {"resource": {"resourceType": "Encounter", "id": "enc-1", "status": "finished", "class": {"system":"http://terminology.hl7.org/CodeSystem/v3-ActCode","code":"AMB"}, "subject":{"reference":"Patient/pat-1"}, "period": {"start":"2025-08-10","end":"2025-08-10"}}},
            {"resource": {"resourceType": "Condition", "id": "cond-1", "subject":{"reference":"Patient/pat-1"}, "encounter":{"reference":"Encounter/enc-1"}, "code":{"coding":[{"system":"http://hl7.org/fhir/sid/icd-10-cm","code":"J20.9","display":"Acute bronchitis, unspecified organism"}]}}},
            {"resource": {"resourceType": "Claim", "id": "clm-1", "status":"active", "type":{"coding":[{"system":"http://terminology.hl7.org/CodeSystem/claim-type","code":"professional"}]}, "use":"claim", "patient":{"reference":"Patient/pat-1"}, "created":"2025-08-21T16:20:10Z", "enterer":{"identifier":{"system":"urn:npi:provider","value":"1234567890"}}, "insurer":{"display":"Blue Cross Blue Shield"},
                            "diagnosis":[{"sequence":1, "diagnosisReference":{"reference":"Condition/cond-1"}}],
                            "item":[{"sequence":1, "productOrService":{"coding":[{"system":"http://www.ama-assn.org/go/cpt","code":"99213","display":"Office visit, est. patient, low MDM"}]}, "servicedDate":"2025-08-10", "encounter":[{"reference":"Encounter/enc-1"}]}],
                            "supportingInfo":[{"sequence":1, "category":{"coding":[{"system":"http://terminology.hl7.org/CodeSystem/claiminformationcategory","code":"info"}]}, "valueString":"E/M assumes patient status=established (confidence=0.58)"}] }},
        ]
    }

    load_sample = st.button("Use tiny built‑in sample")

    bundle_data: Optional[Dict[str, Any]] = None
    if up is not None:
        try:
            bundle_data = json.load(up)
            st.success("Uploaded bundle parsed ✅")
        except Exception as e:
            st.error(f"Upload parse error: {e}")
    elif raw.strip():
        try:
            bundle_data = json.loads(raw)
            st.success("Pasted bundle parsed ✅")
        except Exception as e:
            st.error(f"Paste parse error: {e}")
    elif load_sample:
        bundle_data = SAMPLE_BUNDLE
        st.info("Loaded built‑in sample")

# --- Processing ---
parsed = None
if bundle_data:
    try:
        parsed = parse_fhir_bundle(bundle_data)
    except Exception as e:
        st.error(f"Bundle parse error: {e}")

if parsed:
    st.subheader("2) Extracted Summary")
    c1, c2, c3 = st.columns(3)
    with c1:
        pat = parsed.get("patient") or {}
        pat_name = " ".join((pat.get("name", [{}])[0].get("given", [""])[0], pat.get("name", [{}])[0].get("family", ""))).strip() or "Patient"
        st.metric("Patient", pat_name)
        st.caption(f"MRN: {(pat.get('identifier',[{}])[0]).get('value','—')}")
    with c2:
        clm = parsed.get("claim") or {}
        payer = parsed.get("payer") or "—"
        st.metric("Payer", payer)
        st.caption(f"Claim ID: {clm.get('id','—')}")
    with c3:
        enc = parsed.get("encounter") or {}
        st.metric("Encounter Class", ((enc.get("class") or {}).get("display") or (enc.get("class") or {}).get("code") or "—"))
        st.caption(f"Date: {(enc.get('period') or {}).get('start','—')}")

    st.write("**Diagnoses (ICD‑10)**")
    dx_tbl = [{"seq": d.get("sequence"), "code": d.get("code"), "display": d.get("display")} for d in parsed.get("diagnoses", [])]
    st.dataframe(dx_tbl, hide_index=True, use_container_width=True)

    st.write("**Requested Services**")
    svc_rows = []
    for s in parsed.get("services", []):
        for c in s.get("codes", []):
            svc_rows.append({
                "seq": s.get("sequence"),
                "date": s.get("servicedDate"),
                "family": code_system_family(c.get("system")),
                "code": c.get("code"),
                "display": c.get("display"),
            })
    st.dataframe(svc_rows, hide_index=True, use_container_width=True)

    st.subheader("3) Decide Prior Auth")
    decisions = decide_prior_auth(parsed.get("payer"), parsed.get("services", []), parsed.get("diagnoses", []), rules)
    st.dataframe(decisions, hide_index=True, use_container_width=True)

    any_required = any(d.get("requires_pa") for d in decisions)
    if any_required:
        st.success("At least one requested service requires Prior Authorization ✅")
    else:
        st.info("No requested services require Prior Authorization under the current rules.")

    st.subheader("4) Build Outputs")
    out_cols = st.columns(3)
    with out_cols[0]:
        try:
            preauth_bundle = build_preauth_fhir_claim(bundle_data)
            st.code(json.dumps(preauth_bundle, indent=2)[:2000] + ("\n…" if len(json.dumps(preauth_bundle))>2000 else ""), language="json")
            st.download_button("Download FHIR Preauth Claim (JSON)", data=json.dumps(preauth_bundle, indent=2), file_name="preauth_claim_bundle.json", mime="application/json")
        except Exception as e:
            st.error(f"Preauth build error: {e}")

    with out_cols[1]:
        x12_stub = build_x12_278_stub(parsed, decisions)
        st.code(json.dumps(x12_stub, indent=2)[:2000] + ("\n…" if len(json.dumps(x12_stub))>2000 else ""), language="json")
        st.download_button("Download 278 Stub (JSON)", data=json.dumps(x12_stub, indent=2), file_name="x12_278_stub.json", mime="application/json")

    with out_cols[2]:
        cover = generate_cover_letter(parsed, decisions)
        st.text_area("Cover Letter (you can edit before download)", value=cover, height=280, key="cover_text")
        st.download_button("Download Cover Letter (TXT)", data=st.session_state["cover_text"], file_name="prior_auth_cover_letter.txt", mime="text/plain")

    st.divider()
    st.markdown("### 5) Attachments (optional demo)")
    st.caption("Upload progress notes, imaging orders, labs, etc. (Demo only; not transmitted)")
    files = st.file_uploader("Upload attachments", accept_multiple_files=True)
    if files:
        st.write(f"{len(files)} file(s) attached")
        for f in files:
            st.write("•", f.name, f"({f.size} bytes)")

else:
    st.info("Upload or paste a FHIR bundle to begin, or click **Use tiny built‑in sample**.")

st.divider()
st.markdown(
    "**Note**: This demo applies simplistic payer rules and generates example outputs (FHIR preauth Claim, 278‑style stub, and a cover letter).\n"
    "For production, integrate Da Vinci PAS / payer APIs, real rule catalogs, attachments, and audit trails."
)
