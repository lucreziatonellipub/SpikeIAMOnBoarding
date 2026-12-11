import os
import io
import re
import sys
import logging
import json
import requests
import urllib3
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import (Flask, request, redirect, url_for, session, jsonify,
                   render_template_string, flash, send_file)
import time
from sqlalchemy import or_
from sqlalchemy.exc import OperationalError
from docx import Document
from docx.shared import Pt, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from dotenv import load_dotenv
from database import get_db, engine
from schema import try_ensure_schema
from answer_review import ReviewError, review_answers, review_payload, review_source
from scoring import calculate_suggested_criticality, effective_criticality, has_answer, open_review_items
import solution_design_docx as sd_docx
from design_coverage import complete_design, coverage as design_coverage
from concurrent.futures import ThreadPoolExecutor
from models import OnboardingSession, OnboardingChatCheckpoint, Question, Base
from interview_state import interview_started

# Load environment variables
load_dotenv()
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Configuration
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "spike2025")
SECRET_KEY = os.getenv("SECRET_KEY", "spike-admin-secret-key-change-in-prod")
SYSTEM_TYPES = ["Generic", "AD-Azure", "Target DB", "SAP", "LDAP"]

# Azure OpenAI Configuration
AZURE_LLM_URL = os.getenv("AZURE_LLM_URL", "https://spikeiam-genai-resource.cognitiveservices.azure.com/openai/responses?api-version=2025-04-01-preview")
AZURE_API_KEY = os.getenv("AZURE_API_KEY", "")
AZURE_LLM_MODEL = os.getenv("AZURE_LLM_MODEL", "gpt-5.4-mini")

# Flask app
app = Flask(__name__)
app.secret_key = SECRET_KEY

# =============================================================================
# LOGGING
# =============================================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    stream=sys.stdout,
    force=True,
)

logger = logging.getLogger("spike-admin")
app.logger.handlers = logger.handlers
app.logger.setLevel(getattr(logging, LOG_LEVEL, logging.DEBUG))

logger.info("Spike Admin dashboard module loaded")
logger.info("Configured system types: %s", SYSTEM_TYPES)
logger.info("Azure model configured as: %s", AZURE_LLM_MODEL)
logger.info("Azure API key present: %s", "yes" if bool(AZURE_API_KEY) else "no")

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('authenticated'):
            logger.debug("Unauthenticated request redirected to login: %s %s", request.method, request.path)
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


@app.before_request
def log_request_start():
    logger.info("REQ  %s %s from %s", request.method, request.path, request.remote_addr)


# The schema is brought up to date on the first request that reaches the DB,
# so a `git pull` + restart is enough for colleagues. If the DB is down we
# retry at most every SCHEMA_RETRY_SECONDS instead of on every request.
app.config.setdefault('ENSURE_SCHEMA', True)
SCHEMA_RETRY_SECONDS = 30
_schema_state = {'ready': False, 'last_attempt': 0.0}


@app.before_request
def ensure_database_schema():
    if _schema_state['ready'] or not app.config['ENSURE_SCHEMA'] or request.endpoint in (None, 'static'):
        return
    now = time.monotonic()
    if now - _schema_state['last_attempt'] < SCHEMA_RETRY_SECONDS:
        return
    _schema_state['last_attempt'] = now
    _schema_state['ready'] = try_ensure_schema(engine)


DB_DOWN_MESSAGE = ('Database not reachable. Start PostgreSQL '
                   '(Docker Desktop, then: docker compose up -d db) and reload the page.')


@app.errorhandler(OperationalError)
def database_unavailable(error):
    logger.error("DB_UNAVAILABLE %s %s: %s", request.method, request.path, error.orig)
    if request.path.startswith('/api/'):
        return jsonify({'error': DB_DOWN_MESSAGE}), 503
    return DB_DOWN_MESSAGE, 503, {'Content-Type': 'text/plain; charset=utf-8'}


@app.after_request
def log_request_end(response):
    logger.info("RES  %s %s -> %s", request.method, request.path, response.status_code)
    return response


# =============================================================================
# SOLUTION DESIGN TEMPLATE STRUCTURE
# =============================================================================

SOLUTION_DESIGN_TEMPLATE_PROMPT = """
You MUST generate the Solution Design document following the EFG Solution Design structure.

Critical grounding rules:
- Use ONLY the interview data provided in the current OnboardingSession.
- Do NOT fill a field with generic assumptions.
- Before writing [TO BE DEFINED], verify that no interview answer directly or indirectly provides that information.
- If an answer partially covers a section, write the available part and use [TO BE DEFINED] only for the missing sub-fields.
- Never mark an entire section as [TO BE DEFINED] if at least one interview answer can be used inside that section.
- Keep the wording professional and consistent with enterprise IAM / IGA documentation.
- Output valid markdown only. Do not include code fences.

DOCUMENT STRUCTURE TO FOLLOW:

# Purpose of the Document

{company} has started a broad project initiative with the aim of installing and integrating a new IGA solution within the company context aimed at managing the life cycle of users, organizations and access rights in a more effective and efficient way, as well as the internal processes related to them, provisioning and synchronization from the main target systems, RBAC model and SoD rules implementation.

The purpose of the document, after a brief introduction on the project requirements, is to describe in depth the solution adopted both in terms of available functionalities and in architectural terms, describing at a high level the individual components and their interaction and integration mechanisms. In the last part, it also describes the chosen approach in terms of integration of the target systems with a detailed explanation of the configured components.

The document is intended for an audience with technical knowledge in the IT and UAM areas of {company}.

# References

| DOCUMENT TITLE | DESCRIPTION |
|---|---|
| {company} - IGA - Installation Manual | Installation Manual of the system. |
| {company} - IGA - Requirements Specifics | Descriptive document of as-is context, functional and non-functional requirements, constraints and project deliverables. |

# Definitions, Abbreviations and Acronyms

| TERM / ABBREVIATION | DEFINITION |
|---|---|
| ABAC | Attribute-Based Access Control |
| AD | Active Directory |
| Azure AD / Entra ID | Microsoft cloud identity platform used for authentication, synchronization, or license management where applicable |
| DB | Database |
| IGA | Identity Governance and Administration |
| RBAC | Role-Based Access Control |
| SoD | Segregation of Duties |
| UAM | User Access Management |

# Project Goals

## Current State (As-Is)
Describe the current state using the interview data:
- Current account creation, modification, disabling, and access assignment process
- Current manual, semi-automatic, or automatic steps
- Available authoritative sources only if mentioned
- Current target-system management model
- Current identity/account linking logic, if available

## Current Issues
Describe issues supported by interview evidence. If no issue is explicit, write:
[TO BE DEFINED]

Possible issue categories to populate only when supported by the interview:
- User productivity lost due to manual provisioning process
- Unnecessary administrative overhead
- Reduced security or audit risk
- Poor user experience
- Lack of integration or inconsistent lifecycle process

## Project Objectives
Describe objectives that logically follow from the interview data:
- Life cycle management of identities and accounts
- Management of target systems, accounts, and access rights
- Authorization management and RBAC/ABAC model
- Governance and recertification campaigns
- SoD rules
- Reporting, auditing, and monitoring activities

# Solution Description

## One Identity Manager Overview
Describe the IGA capabilities relevant to the received interview:
- Identity and organizational unit life cycle
- Access rights management
- Access requests and approval workflows
- Management of rules and roles (RBAC/ABAC)
- Target systems management
- Recertification of access rights
- SoD rules
- Auditing, reporting, and monitoring

## One Identity Manager Architecture
Describe the standard One Identity Manager architecture:
- Central Repository
- Web Server and Application Server
- Job Server / Provisioning Server
- Object Layer
- Administrative Clients

# Architecture Overview

## Project Environments
Use interview answers about environments, e.g. PROD, DEV, TEST, UAT, sandbox, or additional instances. If only partial information is provided, list known environments and mark missing details as [TO BE DEFINED].

## Test Environment Details
One markdown table with columns: Component | Processor | Memory | Hard drive | OS | Additional software,
and one row each for Workstation, Job Server, Application Server, Database.
Fill only cells supported by the interview; every other cell is [TO BE DEFINED]. Do not repeat this as bullet lists.

## Production Environment Details
Same single table as the Test Environment. Fill only cells supported by the interview.

## High Availability, Backup and Disaster Recovery
Use interview evidence if present. Otherwise write [TO BE DEFINED].

# Integration with Authoritative Sources and Target Systems

## Integration with Authoritative Sources
Describe authoritative sources only if mentioned in the interview. For each source:
- Source name
- Connector type
- Connection details
- Read/write mode
- Synchronization schedule
- Identity linking logic

If no authoritative source is mentioned, write [TO BE DEFINED].

## Integration with Target Systems

### Target System Summary
- Company: {company}
- Target System name: {target_system}
- System type: {system_type}
- Deployment model
- Network location
- Authentication mechanism
- Authorization/profiling mechanism
- Available environments or instances

### Connector and Connection Configuration
Based on system type and interview data:
- For AD-Azure: AD / Azure AD connector details, domains, domain controllers if known, Azure AD Connect schedule, synchronization scope, relevant network/firewall constraints.
- For LDAP: LDAP connector details, domains, synchronization scope, relevant network/firewall constraints.
- For Target DB: Generic Database Connector details, database technology, server/database/schema/table names if available, service account, expected privileges, read/write mode.
- For SAP: SAP connector details if available.
- For Generic: connector type must be derived from interview answers; otherwise [TO BE DEFINED].

### Account Definition and Identity Linking
Use interview answers about:
- Unique username/key
- SAMAccountName / UPN convention
- Employee ID, Central Account, login name, or application key
- Multiple account/profile behavior
- Account definition name, if inferable from target system name

### Attribute Mapping Logic
Use interview answers about:
- Mandatory and optional attributes
- User status attributes and values
- OU placement rules
- Group assignment rules
- License assignment rules
- Synchronization scope
- Database user/profile/access-right tables

### Access Rights / Entitlements
Use interview answers about:
- Groups, roles, profiles, permissions, access-right tables
- Naming convention
- Description availability
- Business/application owner if mentioned
- Standard/default assignments
- Exceptions or special cases

### Synchronization and Provisioning
Use interview answers about:
- Synchronization schedule
- Read-only or read/write behavior
- Manual, semi-automatic, or automatic provisioning
- Service account privileges
- Constraints and custom scenarios

# RBAC Model

## Import of Business Roles
Use interview data about groups, roles, access rights, naming convention, default assignment rules, and entitlement structures. If no business-role import model is described, write [TO BE DEFINED].

## Managing Business Roles via Web Portal
Describe request, approval, assignment, and removal workflows only if supported by the interview. Otherwise write [TO BE DEFINED].

# Joiner, Mover and Leaver Processes

## Account Automation
For AD-Azure, describe AD account automation using OU, group, license, SAMAccountName/UPN, and lifecycle answers.
For Target DB, describe database user-record creation, modification, status management, and access-right assignment answers.
For any missing sub-field, use [TO BE DEFINED].

## Management of Admin Accounts
Use admin, privileged profile, technical account, service account, or application support answers. Otherwise [TO BE DEFINED].

## Movers - Access Revocation
Use answers about department changes, role changes, OU moves, profile updates, and revocation. Otherwise [TO BE DEFINED].

## Identity and Account Deactivation
Use answers about disabling, termination, inactive status, disabled OU, assignment end date, account lock, and deletion. Otherwise [TO BE DEFINED].

## Automatic Deactivation and Deletion
Use answers about retention periods, deletion timelines, status values, and automatic processes. Otherwise [TO BE DEFINED].
"""

# =============================================================================
# TEMPLATES
# =============================================================================

BASE_TEMPLATE = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{ page_title }} - Spike Admin</title>
    <link rel="icon" type="image/svg+xml" href="{{ url_for('static', filename='spike-logo.svg') }}">
    <style>
        :root {
            color-scheme: dark;
            /* Spike Reply: brand teal #004A57 darkened for surfaces, brand yellow #F1B901 as accent */
            --brand-teal: #004a57;
            --brand-yellow: #f1b901;
            --bg-sidebar: #01242b;
            --bg-primary: #032a32;
            --bg-secondary: #01242b;
            --bg-card: #06333c;
            --bg-hover: #0b3f49;
            --bg-raised: #0b3f49;
            --border-color: rgba(214, 236, 240, 0.09);
            --text-primary: #eaf2f3;
            --text-secondary: #a9c0c4;
            --text-muted: #8aa7ac;
            --accent-primary: #f1b901;
            --accent-hover: #ffc824;
            --accent-ink: #01242b;
            --accent-tint: rgba(241, 185, 1, 0.1);
            --accent-success: #4cc38a;
            --accent-warning: #f08a4b;
            --accent-danger: #f2585d;
            --cluster-ad: #6fb0ee;
            --cluster-sap: #f08a4b;
            --cluster-db: #d197c4;
            --cluster-ldap: #8fcf7a;
            --cluster-generic: #8aa7ac;
            --font-mono: ui-monospace, "SF Mono", "Cascadia Mono", Consolas, monospace;
            --ease: cubic-bezier(0.22, 1, 0.36, 1);
            --sidebar-width: 240px;
        }
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
            font-size: 14px;
            line-height: 20px;
            background: var(--bg-primary);
            color: var(--text-primary);
            display: flex;
            min-height: 100vh;
        }
        .sidebar {
            width: var(--sidebar-width);
            background: var(--bg-sidebar);
            border-right: 1px solid var(--border-color);
            padding: 20px 12px;
            position: fixed;
            top: 0;
            left: 0;
            height: 100vh;
            overflow-y: auto;
            display: flex;
            flex-direction: column;
            gap: 2px;
        }
        .sidebar-brand {
            font-size: 16px;
            line-height: 20px;
            font-weight: 600;
            color: var(--text-primary);
            padding: 4px 12px 20px;
            display: flex;
            align-items: center;
            gap: 10px;
        }
        .brand-mark { width: 26px; height: 26px; flex: none; display: block; }
        .brand-name { display: flex; flex-direction: column; line-height: 1.15; }
        .brand-name small { font-size: 11px; font-weight: 500; color: var(--accent-primary); letter-spacing: 0.02em; }
        .nav-item {
            display: flex;
            align-items: center;
            gap: 10px;
            height: 36px;
            padding: 0 12px;
            border-radius: 8px;
            color: var(--text-secondary);
            text-decoration: none;
            font-size: 14px;
            transition: background-color 150ms var(--ease), color 150ms var(--ease);
        }
        .nav-item:hover { background: var(--bg-hover); color: var(--text-primary); }
        .nav-item.active {
            background: var(--bg-raised);
            color: var(--text-primary);
            box-shadow: inset 0 1px 0 rgba(255,255,255,0.06);
        }
        .nav-item.active .nav-icon { color: var(--accent-primary); }
        .nav-icon { display: inline-flex; align-items: center; width: 18px; color: var(--text-muted); }
        .nav-icon svg { width: 18px; height: 18px; }
        .sidebar-footer {
            margin-top: auto;
            padding-top: 12px;
            border-top: 1px solid var(--border-color);
        }
        .main-content {
            margin-left: var(--sidebar-width);
            flex: 1;
            min-width: 0;
            padding: 32px;
            max-width: 1600px;
        }
        .page-header { margin-bottom: 24px; }
        .page-header h1 {
            font-size: 28px;
            line-height: 32px;
            font-weight: 500;
            color: var(--text-primary);
        }
        .page-header p { color: var(--text-secondary); margin-top: 4px; }
        .card {
            background: var(--bg-card);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 24px;
            margin-bottom: 24px;
        }
        .card-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 16px;
            margin-bottom: 16px;
        }
        .card-header h2, .card-header h3 {
            font-size: 16px;
            line-height: 24px;
            font-weight: 500;
        }
        .card-meta { font-size: 12px; color: var(--text-muted); font-family: var(--font-mono); }
        .btn {
            height: 36px;
            padding: 0 16px;
            border-radius: 8px;
            border: 1px solid var(--border-color);
            font: inherit;
            font-size: 13px;
            font-weight: 500;
            cursor: pointer;
            transition: background-color 150ms var(--ease), color 150ms var(--ease), transform 120ms var(--ease);
            text-decoration: none;
            display: inline-flex;
            align-items: center;
            gap: 8px;
            background: var(--bg-raised);
            color: var(--text-primary);
        }
        .btn:active { transform: scale(0.98); }
        .btn:focus-visible, .form-control:focus-visible, a:focus-visible, button:focus-visible {
            outline: 2px solid var(--accent-primary);
            outline-offset: 2px;
        }
        .btn-primary {
            background: var(--accent-primary);
            color: var(--accent-ink);
            border-color: transparent;
            box-shadow: inset 0 1px 0 rgba(255,255,255,0.12);
        }
        .btn-primary:hover { background: var(--accent-hover); }
        .btn-danger { background: transparent; color: var(--accent-danger); border-color: rgba(242,88,93,0.35); }
        .btn-danger:hover { background: rgba(242,88,93,0.1); }
        .btn-sm { height: 28px; padding: 0 10px; font-size: 12px; border-radius: 6px; }
        .table-container { overflow-x: auto; }
        table { width: 100%; border-collapse: collapse; }
        th, td {
            padding: 10px 12px;
            text-align: left;
            border-bottom: 1px solid var(--border-color);
        }
        th { font-size: 12px; font-weight: 400; color: var(--text-muted); }
        td { font-size: 14px; color: var(--text-secondary); font-variant-numeric: tabular-nums; }
        tbody tr { transition: background-color 150ms var(--ease); }
        tbody tr:hover { background: rgba(214,236,240,0.03); }
        tbody tr:last-child td { border-bottom: 0; }
        .badge {
            --dot: var(--cluster-generic);
            display: inline-flex;
            align-items: center;
            gap: 6px;
            height: 22px;
            padding: 0 8px;
            border-radius: 6px;
            border: 1px solid var(--border-color);
            background: var(--bg-raised);
            color: var(--text-secondary);
            font-family: var(--font-mono);
            font-size: 12px;
            white-space: nowrap;
        }
        .badge::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--dot); }
        .badge-ad-azure { --dot: var(--cluster-ad); }
        .badge-target-db { --dot: var(--cluster-db); }
        .badge-sap { --dot: var(--cluster-sap); }
        .badge-ldap { --dot: var(--cluster-ldap); }
        .badge-active { --dot: var(--accent-success); }
        .badge-completed { --dot: var(--text-secondary); }
        .badge-abandoned { --dot: var(--accent-danger); }
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 16px;
            margin-bottom: 24px;
        }
        .stat-card {
            background: var(--bg-card);
            border: 1px solid var(--border-color);
            border-radius: 12px;
            padding: 20px;
        }
        .stat-value {
            font-size: 28px;
            line-height: 32px;
            font-weight: 500;
            color: var(--text-primary);
            font-variant-numeric: tabular-nums;
        }
        .stat-label { font-size: 13px; color: var(--text-secondary); margin-bottom: 8px; }
        .stat-note { font-size: 12px; color: var(--text-muted); margin-top: 4px; }
        .form-group { margin-bottom: 16px; }
        .form-group label {
            display: block;
            font-size: 13px;
            color: var(--text-secondary);
            margin-bottom: 8px;
        }
        .form-control {
            width: 100%;
            padding: 8px 12px;
            border-radius: 8px;
            border: 1px solid var(--border-color);
            background: var(--bg-primary);
            color: var(--text-primary);
            font: inherit;
        }
        .form-control:focus { outline: none; border-color: rgba(241,185,1,0.6); }
        select.form-control { appearance: none; }
        textarea.form-control { min-height: 80px; resize: vertical; }
        .modal-overlay {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(1,20,24,0.7);
            z-index: 1000;
            align-items: center;
            justify-content: center;
        }
        .modal-overlay.active { display: flex; }
        .modal {
            background: var(--bg-card);
            border: 1px solid var(--border-color);
            border-radius: 16px;
            padding: 32px;
            width: 90%;
            max-width: 600px;
            max-height: 80vh;
            overflow-y: auto;
        }
        .modal h2 { margin-bottom: 20px; font-size: 20px; font-weight: 500; }
        .toast-container { position: fixed; top: 24px; right: 24px; z-index: 2000; }
        .toast {
            background: var(--bg-raised);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 12px 16px;
            margin-bottom: 8px;
            font-size: 13px;
            animation: toastIn 220ms var(--ease);
        }
        .toast.success { border-left: 2px solid var(--accent-success); }
        .toast.error { border-left: 2px solid var(--accent-danger); }
        @keyframes toastIn {
            from { transform: translateY(-6px); opacity: 0; }
            to { transform: translateY(0); opacity: 1; }
        }
        @keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
        .pager { display: flex; align-items: center; justify-content: space-between; gap: 20px; padding-top: 16px; margin-top: 8px; border-top: 1px solid var(--border-color); color: var(--text-muted); font-size: 13px; }
        .pager-summary strong { color: var(--text-primary); font-weight: 500; font-variant-numeric: tabular-nums; }
        .pager-controls, .pager-pages, .pager-size { display: flex; align-items: center; gap: 4px; }
        .pager-controls { gap: 24px; }
        .pager-size { gap: 8px; white-space: nowrap; }
        .pager-size select { color: var(--text-primary); background: var(--bg-primary); border: 1px solid var(--border-color); border-radius: 8px; padding: 4px 8px; font: inherit; cursor: pointer; }
        .pager-button { min-width: 32px; height: 32px; padding: 0 8px; border: 1px solid transparent; border-radius: 8px; background: transparent; color: var(--text-secondary); font: inherit; font-variant-numeric: tabular-nums; cursor: pointer; transition: background-color 150ms var(--ease), color 150ms var(--ease); }
        .pager-button:hover:not(:disabled) { background: var(--bg-hover); color: var(--text-primary); }
        .pager-button[aria-current="page"] { background: var(--bg-raised); color: var(--text-primary); border-color: var(--border-color); }
        .pager-button:disabled { opacity: 0.3; cursor: default; }
        .pager-gap { padding: 0 4px; }
        @media (max-width: 800px) { .pager, .pager-controls { flex-wrap: wrap; gap: 12px; } }
        .src-tag { font-family: var(--font-mono); font-size: 11px; color: var(--text-muted); margin-left: 6px; }
        .empty-state { text-align: center; padding: 48px 24px; color: var(--text-muted); }
        .empty-state h3 { font-size: 14px; font-weight: 500; color: var(--text-secondary); margin-bottom: 4px; }
        @media (max-width: 800px) {
            body { display: block; }
            .sidebar {
                position: static;
                width: auto;
                height: auto;
                flex-direction: row;
                flex-wrap: wrap;
                align-items: center;
                padding: 12px 16px;
                border-right: 0;
                border-bottom: 1px solid var(--border-color);
            }
            .sidebar-brand { padding: 0; width: 100%; margin-bottom: 8px; }
            .sidebar-footer { margin-top: 0; padding-top: 0; border-top: 0; margin-left: auto; }
            .main-content { margin-left: 0; padding: 24px 16px; }
        }
        .warn-tag { display: inline-block; font-size: 11px; line-height: 16px; padding: 0 6px; border-radius: 4px; color: var(--accent-warning); border: 1px solid rgba(240,138,75,0.45); white-space: nowrap; }
        .ok-tag { color: var(--accent-success); white-space: nowrap; }
        .visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
        /* Rows that open an interview: the whole row is the target. */
        tr.row-link { cursor: pointer; }
        tr.row-link:hover td { background: var(--bg-hover); }
        tr.row-link:focus-visible { outline: 2px solid var(--accent-primary); outline-offset: -2px; }
        .link-filter { background: none; border: 0; padding: 0; font: inherit; color: inherit; cursor: pointer; text-align: left; text-decoration: underline; text-decoration-color: transparent; text-underline-offset: 3px; transition: text-decoration-color 150ms var(--ease); }
        .link-filter:hover, .link-filter:focus-visible { text-decoration-color: currentColor; }
    </style>
    <link rel="stylesheet" href="{{ url_for('static', filename='interviews.css') }}">
</head>
<body>
    <nav class="sidebar">
        <div class="sidebar-brand"><img class="brand-mark" src="{{ url_for('static', filename='spike-logo.svg') }}" alt=""><span class="brand-name">Spike Admin<small>Reply</small></span></div>
        <a href="{{ url_for('dashboard') }}" class="nav-item {{ 'active' if active_page == 'dashboard' else '' }}">
            <span class="nav-icon"><svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M3 13.125C3 12.504 3.504 12 4.125 12h2.25c.621 0 1.125.504 1.125 1.125v6.75C7.5 20.496 6.996 21 6.375 21h-2.25A1.125 1.125 0 013 19.875v-6.75zM9.75 8.625c0-.621.504-1.125 1.125-1.125h2.25c.621 0 1.125.504 1.125 1.125v11.25c0 .621-.504 1.125-1.125 1.125h-2.25a1.125 1.125 0 01-1.125-1.125V8.625zM16.5 4.125c0-.621.504-1.125 1.125-1.125h2.25C20.496 3 21 3.504 21 4.125v15.75c0 .621-.504 1.125-1.125 1.125h-2.25a1.125 1.125 0 01-1.125-1.125V4.125z"/></svg></span>
            <span>Overview</span>
        </a>
        <a href="{{ url_for('questions_page') }}" class="nav-item {{ 'active' if active_page == 'questions' else '' }}">
            <span class="nav-icon"><svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M9.879 7.519c1.171-1.025 3.071-1.025 4.242 0 1.172 1.025 1.172 2.687 0 3.712-.203.179-.43.326-.67.442-.745.361-1.45.999-1.45 1.827v.75M21 12a9 9 0 11-18 0 9 9 0 0118 0zm-9 5.25h.008v.008H12v-.008z"/></svg></span>
            <span>Questions</span>
        </a>
        <a href="{{ url_for('interviews_page') }}" class="nav-item {{ 'active' if active_page == 'interviews' else '' }}">
            <span class="nav-icon"><svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M20.25 8.511c.884.284 1.5 1.128 1.5 2.097v4.286c0 1.136-.847 2.1-1.98 2.193-.34.027-.68.052-1.02.072v3.091l-3-3c-1.354 0-2.694-.055-4.02-.163a2.115 2.115 0 01-.825-.242m9.345-8.334a2.126 2.126 0 00-.476-.095 48.64 48.64 0 00-8.048 0c-1.131.094-1.976 1.057-1.976 2.192v4.286c0 .837.46 1.58 1.155 1.951m9.345-8.334V6.637c0-1.621-1.152-3.026-2.76-3.235A48.455 48.455 0 0011.25 3c-2.115 0-4.198.137-6.24.402-1.608.209-2.76 1.614-2.76 3.235v6.226c0 1.621 1.152 3.026 2.76 3.235.577.075 1.157.14 1.74.194V21l4.155-4.155"/></svg></span>
            <span>Interviews</span>
        </a>
        <a href="{{ url_for('clients_page') }}" class="nav-item {{ 'active' if active_page == 'clients' else '' }}">
            <span class="nav-icon"><svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M2.25 21h19.5M3.75 3v18m4.5-18v18m4.5-18v18m4.5-18v18m4.5-18v18M3.75 3h16.5M3.75 21h16.5M5.25 6h.008v.008H5.25V6zm0 3h.008v.008H5.25V9zm0 3h.008v.008H5.25V12zm4.5-6h.008v.008H9.75V6zm0 3h.008v.008H9.75V9zm0 3h.008v.008H9.75V12zm4.5-6h.008v.008h-.008V6zm0 3h.008v.008h-.008V9zm0 3h.008v.008h-.008V12zm4.5-6h.008v.008h-.008V6zm0 3h.008v.008h-.008V9zm0 3h.008v.008h-.008V12z"/></svg></span>
            <span>Clients</span>
        </a>
        <div class="sidebar-footer">
            <a href="{{ url_for('logout') }}" class="nav-item">
                <span class="nav-icon"><svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" d="M15.75 9V5.25A2.25 2.25 0 0013.5 3h-6a2.25 2.25 0 00-2.25 2.25v13.5A2.25 2.25 0 007.5 21h6a2.25 2.25 0 002.25-2.25V15m3 0l3-3m0 0l-3-3m3 3H9"/></svg></span>
                <span>Logout</span>
            </a>
        </div>
    </nav>
    <main class="main-content">
        <div class="page-header">
            <h1>{{ page_title }}</h1>
        </div>
        <div id="toast-container" class="toast-container"></div>
        {% block content %}{% endblock %}
    </main>
    <div class="modal-overlay" id="sessionModal" role="dialog" aria-modal="true" aria-labelledby="sessionModalTitle">
        <div class="modal interview-dialog">
            <div class="interview-dialog-header">
                <div><div class="detail-eyebrow">Interview details</div><h2 id="sessionModalTitle">Interview Details</h2></div>
                <button class="detail-close" aria-label="Close interview details" onclick="closeInterviewDetails()">&times;</button>
            </div>
            <div id="sessionModalContent"></div>
        </div>
    </div>
    <script>
        function showToast(message, type = 'success') {
            const container = document.getElementById('toast-container');
            const toast = document.createElement('div');
            toast.className = 'toast ' + type;
            toast.textContent = message;
            container.appendChild(toast);
            setTimeout(() => toast.remove(), 4000);
        }
        // Shared pager: o = {page, pages, total, size, noun, onPage(page), onSize(size)}
        function renderPager(el, o) {
            const start = o.total ? (o.page - 1) * o.size + 1 : 0;
            const end = Math.min(o.page * o.size, o.total);
            const visible = [...new Set([1, o.pages, o.page - 1, o.page, o.page + 1])]
                .filter(p => p >= 1 && p <= o.pages).sort((a, b) => a - b);
            let numbers = '';
            visible.forEach((p, i) => {
                if (i && p - visible[i - 1] > 1) numbers += '<span class="pager-gap">…</span>';
                numbers += '<button type="button" class="pager-button" data-page="' + p + '" aria-label="Page ' + p + '"' + (p === o.page ? ' aria-current="page"' : '') + '>' + p + '</button>';
            });
            el.className = 'pager';
            const sizeControl = o.sizes === false ? '' : '<label class="pager-size">Rows per page <select aria-label="Rows per page">' +
                (o.sizes || [10, 25, 50, 100]).map(n => '<option value="' + n + '"' + (n === o.size ? ' selected' : '') + '>' + n + '</option>').join('') +
                '</select></label>';
            el.innerHTML = '<div class="pager-summary"><strong>' + start + '–' + end + '</strong> of ' + o.total + ' ' + o.noun + '</div>' +
                '<div class="pager-controls">' + sizeControl + '<nav class="pager-pages" aria-label="Pages">' +
                '<button type="button" class="pager-button" data-page="' + (o.page - 1) + '" aria-label="Previous page"' + (o.page <= 1 ? ' disabled' : '') + '>&#8249;</button>' +
                numbers +
                '<button type="button" class="pager-button" data-page="' + (o.page + 1) + '" aria-label="Next page"' + (o.page >= o.pages ? ' disabled' : '') + '>&#8250;</button></nav></div>';
            el.querySelectorAll('[data-page]').forEach(b => b.addEventListener('click', () => o.onPage(Number(b.dataset.page))));
            el.querySelector('select')?.addEventListener('change', e => o.onSize(Number(e.target.value)));
        }
        // Marks a criticality that is only the automatic suggestion, not yet confirmed by an admin.
        function suggestedTag(item) {
            return item.criticality_source === 'suggested'
                ? '<span class="src-tag" title="Suggested from the answer review, not confirmed yet">suggested</span>' : '';
        }
        function formatScore(value) {
            if (value === null || value === undefined) return '—';
            const n = Number(value);
            return (Number.isInteger(n) ? n : n.toFixed(1)) + '';
        }
        // "3 days ago" for the last month, the date itself after that.
        function timeAgo(iso) {
            if (!iso) return '';
            const minutes = Math.max(0, (Date.now() - new Date(iso).getTime()) / 60000);
            if (minutes < 1) return 'just now';
            for (const [limit, unit, per] of [[60, 'minute', 1], [60 * 24, 'hour', 60], [60 * 24 * 30, 'day', 60 * 24]]) {
                if (minutes < limit) {
                    const n = Math.floor(minutes / per);
                    return n + ' ' + unit + (n === 1 ? '' : 's') + ' ago';
                }
            }
            return new Date(iso).toLocaleDateString(undefined, {day: '2-digit', month: 'short', year: 'numeric'});
        }
        function shortDay(iso) {
            return iso ? new Date(iso).toLocaleDateString(undefined, {day: '2-digit', month: 'short'}) : '';
        }
        function stalledTag(item) {
            return item.stalled ? ' <span class="warn-tag" title="No activity for {{ stalled_days }} days or more">stalled</span>' : '';
        }
        function escapeHtml(text) {
            if (!text) return '';
            const div = document.createElement('div');
            div.textContent = text;
            return div.innerHTML;
        }
    </script>
    <script src="{{ url_for('static', filename='interview-details.js') }}"></script>
    {% block scripts %}{% endblock %}
</body>
</html>
'''

LOGIN_TEMPLATE = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Login - Spike Admin</title>
    <link rel="icon" type="image/svg+xml" href="{{ url_for('static', filename='spike-logo.svg') }}">
    <style>
        :root {
            --bg-primary: #032a32;
            --bg-card: #06333c;
            --border-color: rgba(214, 236, 240, 0.09);
            --text-primary: #eaf2f3;
            --text-muted: #a9c0c4;
            --accent-primary: #f1b901;
            --accent-hover: #ffc824;
            --accent-ink: #01242b;
            --accent-danger: #f2585d;
        }
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif;
            background: var(--bg-primary);
            color: var(--text-primary);
            display: flex;
            align-items: center;
            justify-content: center;
            min-height: 100vh;
        }
        .login-card {
            background: var(--bg-card);
            border: 1px solid var(--border-color);
            border-radius: 16px;
            padding: 40px;
            width: 100%;
            max-width: 400px;
        }
        .login-brand {
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 14px;
            text-align: center;
            font-size: 1.25rem;
            font-weight: 600;
            color: var(--text-primary);
            margin-bottom: 32px;
        }
        .form-group { margin-bottom: 20px; }
        .form-group label {
            display: block;
            font-size: 0.85rem;
            color: var(--text-muted);
            margin-bottom: 8px;
        }
        .form-control {
            width: 100%;
            padding: 12px 16px;
            border-radius: 8px;
            border: 1px solid var(--border-color);
            background: var(--bg-primary);
            color: var(--text-primary);
            font-size: 0.95rem;
        }
        .form-control:focus { outline: none; border-color: var(--accent-primary); }
        .btn-login {
            width: 100%;
            padding: 12px;
            border-radius: 8px;
            border: none;
            background: var(--accent-primary);
            color: var(--accent-ink);
            font-size: 0.95rem;
            font-weight: 500;
            cursor: pointer;
            transition: background-color 150ms cubic-bezier(0.22, 1, 0.36, 1);
        }
        .btn-login:hover { background: var(--accent-hover); }
        .error-msg {
            background: rgba(242,88,93,0.1);
            border: 1px solid var(--accent-danger);
            border-radius: 8px;
            padding: 10px 14px;
            font-size: 0.85rem;
            color: var(--accent-danger);
            margin-bottom: 16px;
        }
    </style>
</head>
<body>
    <div class="login-card">
        <div class="login-brand"><img src="{{ url_for('static', filename='spike-logo.svg') }}" alt="" width="56" height="56">Spike Admin</div>
        {% if error %}
        <div class="error-msg">{{ error }}</div>
        {% endif %}
        <form method="POST">
            <div class="form-group">
                <label>Password</label>
                <input type="password" name="password" class="form-control" placeholder="Enter admin password" autofocus>
            </div>
            <button type="submit" class="btn-login">Login</button>
        </form>
    </div>
</body>
</html>
'''

DASHBOARD_TEMPLATE = '''
{% extends base %}
{% block content %}
<style>
.overview-stats { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.cluster-bar { display: flex; height: 12px; border-radius: 4px; overflow: hidden; background: var(--bg-raised); gap: 2px; margin-bottom: 12px; }
.cluster-bar span { display: block; height: 100%; }
.cluster-legend { display: flex; flex-wrap: wrap; gap: 16px; font-size: 12px; color: var(--text-secondary); margin-bottom: 20px; }
.cluster-legend span { display: inline-flex; align-items: center; gap: 6px; }
.cluster-legend i, .cluster-tag i { width: 6px; height: 6px; border-radius: 50%; display: inline-block; }
.cluster-tag { display: inline-flex; align-items: center; gap: 6px; min-width: 64px; height: 22px; padding: 0 8px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-raised); font-family: var(--font-mono); font-size: 12px; color: var(--text-secondary); }
.cluster-tag.is-small { min-width: 0; height: 20px; font-size: 11px; padding: 0 6px; }
.cluster-table th, .queue th, .cluster-table td, .clients-table th { white-space: nowrap; }
.cluster-table tbody tr { cursor: pointer; }
.cluster-table tbody tr[aria-pressed="true"] { background: var(--accent-tint); box-shadow: inset 2px 0 0 var(--accent-primary); }
.cluster-table tbody tr.is-empty { color: var(--text-muted); }
.cluster-table td.num, .cluster-table th.num, .queue th.num, .queue td.num, .clients-table .num, .recent .num { text-align: right; }
.num-strong { color: var(--text-primary); }
.num-critical { color: var(--accent-danger); }
/* Each row: a wide card and a narrow one, always the same height. Rows have a fixed height
   and lists are paged, so the layout does not depend on how much data there is. */
.overview-grid { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 24px; align-items: stretch; margin-bottom: 24px; }
.overview-grid > .card { margin-bottom: 0; }
.ov-card { display: flex; flex-direction: column; min-width: 0; }
.ov-body { flex: 1; min-height: calc(var(--rows, 5) * var(--row-h, 64px) + 40px); }
.ov-body > .empty-state { padding-top: 64px; }
.ov-pager { margin-top: auto; }
.ov-pager:empty { display: none; }
.ov-card .pager { flex-wrap: wrap; gap: 8px 16px; }
/* Taller than any row content, so every page of a list has the same height. */
.queue tbody tr, .recent tbody tr, .cluster-table tbody tr { height: 64px; }
.clients-table tbody tr { height: 68px; }
#actionsCard .actions-list { flex: 1; display: flex; flex-direction: column; }
#actionsCard .actions-list li { flex: 1; display: flex; }
#actionsCard .actions-list a { flex: 1; align-content: center; }
.queue-rank { font-family: var(--font-mono); font-size: 12px; color: var(--text-muted); width: 32px; }
.queue-system { color: var(--text-primary); font-weight: 500; }
.queue-company { font-size: 12px; color: var(--text-muted); }
.crit { display: flex; align-items: center; gap: 8px; justify-content: flex-end; }
.crit-track { display: block; width: 96px; height: 4px; border-radius: 2px; background: var(--bg-raised); overflow: hidden; }
.crit-fill { display: block; height: 100%; background: var(--text-secondary); }
.crit-fill.is-critical { background: var(--accent-danger); }
.crit-value { width: 36px; text-align: right; font-variant-numeric: tabular-nums; }
.unset { color: var(--text-muted); font-size: 12px; }
.filter-note { display: flex; align-items: center; gap: 8px; }
.filter-note .btn { font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; }
a.stat-link { color: inherit; text-decoration: none; transition: border-color 150ms var(--ease); }
a.stat-link:hover { border-color: rgba(241,185,1,0.5); }
a.stat-link:focus-visible { outline: 2px solid var(--accent-primary); outline-offset: 2px; }
.queue-company a, .client-name a { color: inherit; }
.client-name a { text-decoration: none; }
.client-name a:hover, .client-name a:focus-visible { text-decoration: underline; text-underline-offset: 3px; }
/* Clients */
.client-name { color: var(--text-primary); font-weight: 500; }
.client-tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.client-sub { font-size: 12px; color: var(--text-muted); }
.clients-table .crit-track { width: 56px; }
.st-pill { display: inline-flex; align-items: center; gap: 6px; height: 22px; padding: 0 8px; border-radius: 6px; font-size: 12px; white-space: nowrap; border: 1px solid var(--border-color); }
.st-pill i { width: 6px; height: 6px; border-radius: 50%; display: inline-block; }
.st-pill[data-status="review"] { color: var(--accent-warning); } .st-pill[data-status="review"] i { background: var(--accent-warning); }
.st-pill[data-status="in_progress"] { color: var(--cluster-ad); } .st-pill[data-status="in_progress"] i { background: var(--cluster-ad); }
.st-pill[data-status="ready"] { color: var(--accent-primary); } .st-pill[data-status="ready"] i { background: var(--accent-primary); }
.st-pill[data-status="designed"] { color: var(--accent-success); } .st-pill[data-status="designed"] i { background: var(--accent-success); }
tr.client-row { cursor: pointer; }
tr.client-row:hover td { background: var(--bg-hover); }
tr.client-row:focus-visible { outline: 2px solid var(--accent-primary); outline-offset: -2px; }
/* Actions */
.actions-list { list-style: none; margin: 0; padding: 0; }
.actions-list li + li { border-top: 1px solid var(--border-color); }
.actions-list a { display: grid; grid-template-columns: 44px minmax(0, 1fr); gap: 4px 12px; align-items: baseline; padding: 12px 4px; color: inherit; text-decoration: none; border-radius: 6px; }
.actions-list a:hover { background: var(--bg-hover); }
.actions-list a:focus-visible { outline: 2px solid var(--accent-primary); outline-offset: -2px; }
.action-count { font-size: 20px; font-variant-numeric: tabular-nums; color: var(--text-primary); text-align: right; }
.action-count.is-zero { color: var(--text-muted); }
.action-title { color: var(--text-primary); font-size: 13px; }
.action-note { grid-column: 2; font-size: 12px; color: var(--text-muted); line-height: 18px; }
.recent .progress-mini { display: inline-block; width: 48px; height: 4px; border-radius: 2px; background: var(--bg-raised); overflow: hidden; vertical-align: middle; margin-right: 6px; }
.recent .progress-mini span { display: block; height: 100%; background: var(--accent-primary); }
.recent td:first-child { color: var(--text-primary); }
@media (max-width: 1100px) { .overview-grid { grid-template-columns: 1fr; } .overview-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 800px) { .cluster-table .hide-sm, .queue .hide-sm, .clients-table .hide-sm { display: none; } }
</style>

<div class="stats-grid overview-stats">
    <a class="stat-card stat-link" href="#clientsCard">
        <div class="stat-label">Clients</div>
        <div class="stat-value" id="statClients">–</div>
        <div class="stat-note" id="statClientsNote">&nbsp;</div>
    </a>
    <a class="stat-card stat-link" href="{{ url_for('interviews_page') }}">
        <div class="stat-label">Target systems</div>
        <div class="stat-value" id="statSystems">–</div>
        <div class="stat-note" id="statSystemsNote">&nbsp;</div>
    </a>
    <a class="stat-card stat-link" href="{{ url_for('interviews_page') }}?status=completed&crit=high&sort=priority">
        <div class="stat-label">Critical</div>
        <div class="stat-value" id="statCritical">–</div>
        <div class="stat-note" id="statCriticalNote">Criticality at or above threshold</div>
    </a>
    <a class="stat-card stat-link" href="#actionsCard">
        <div class="stat-label">To do</div>
        <div class="stat-value" id="statTodo">–</div>
        <div class="stat-note">Completed systems waiting for an admin action</div>
    </a>
</div>

<div class="card" id="clientsCard">
    <div class="card-header">
        <h2>Clients</h2>
        <div class="filter-note"><span class="card-meta">Most urgent first</span><a class="btn btn-sm" href="{{ url_for('clients_page') }}">All clients</a></div>
    </div>
    <div class="table-container ov-body" id="clientsTable" style="--rows: 6; --row-h: 68px"><div class="empty-state">Loading</div></div>
    <div class="ov-pager" id="clientsPager"></div>
</div>

<div class="overview-grid">
    <div class="card ov-card">
        <div class="card-header">
            <h2>Priority queue</h2>
            <span class="card-meta filter-note" id="queueMeta"></span>
        </div>
        <div class="table-container ov-body" id="priorityQueue" style="--rows: 6"><div class="empty-state">Loading</div></div>
        <div class="ov-pager" id="queuePager"></div>
    </div>
    <div class="card ov-card" id="actionsCard">
        <div class="card-header"><h2>To do</h2></div>
        <ul class="actions-list" id="actionsList"><li class="empty-state">Loading</li></ul>
    </div>
</div>

<div class="overview-grid">
    <div class="card ov-card">
        <div class="card-header">
            <h2>Target systems by connector</h2>
            <span class="card-meta" id="clusterMeta"></span>
        </div>
        <div id="clusterBar" class="cluster-bar" role="img" aria-label="Share of target systems by connector"></div>
        <div id="clusterLegend" class="cluster-legend"></div>
        <div class="table-container" id="clusterTable"><div class="empty-state">Loading</div></div>
    </div>
    <div class="card ov-card">
        <div class="card-header">
            <h2>Recent interviews</h2>
            <a class="btn btn-sm" href="{{ url_for('interviews_page') }}">All interviews</a>
        </div>
        <div class="table-container ov-body" id="recentInterviews" style="--rows: 5"><div class="empty-state">Loading</div></div>
        <div class="ov-pager" id="recentPager"></div>
    </div>
</div>
{% endblock %}

{% block scripts %}
<script>
const CLUSTER_COLORS = {ad: 'var(--cluster-ad)', sap: 'var(--cluster-sap)', db: 'var(--cluster-db)', ldap: 'var(--cluster-ldap)', generic: 'var(--cluster-generic)'};
// Page sizes match the --rows of each list, so a card keeps its height on every page.
const PAGE_SIZE = {clients: 6, queue: 6, recent: 5};
const pages = {clients: 1, queue: 1, recent: 1};
const STALLED_DAYS = {{ stalled_days }};
const INTERVIEWS_URL = "{{ url_for('interviews_page') }}";
const CLIENTS_URL = "{{ url_for('clients_page') }}";
const CLIENT_STATUS = {
    review: {label: 'To review', note: 'Completed systems still need an admin action'},
    in_progress: {label: 'Interview in progress', note: 'Some target systems are still being described'},
    ready: {label: 'Ready for design', note: 'All systems reviewed, criticality confirmed, nothing open'},
    designed: {label: 'Design generated', note: 'An up-to-date Solution Design covers every target system'},
};
const ACTIONS = [
    {key: 'review', title: 'Answers to review', note: 'Completed interviews whose answers were never reviewed'},
    {key: 'confirm', title: 'Criticality to confirm', note: 'Suggested by the answer review, not confirmed by an admin'},
    {key: 'owner', title: 'Owner answers to review', note: 'Answers collected from the system owner, not reviewed yet'},
    {key: 'clarify', title: 'Points to clarify', note: 'Answers to clarify with the system owner'},
];
let overview = null;
let clusterFilter = null;

document.addEventListener('DOMContentLoaded', loadDashboard);
window.onInterviewChanged = () => loadDashboard();

function interviewsLink(params) { return INTERVIEWS_URL + '?' + new URLSearchParams(params).toString(); }

async function loadDashboard() {
    try {
        const response = await fetch('/api/target-systems/overview');
        if (response.redirected) throw new Error('Please log in again');
        if (!response.ok) {
            const body = await response.json().catch(() => ({}));
            throw new Error(body.error || 'Overview unavailable');
        }
        overview = await response.json();
        renderStats();
        renderClients();
        renderActions();
        renderClusters();
        renderQueue();
        renderRecent();
    } catch (err) {
        showToast(err.message, 'error');
        ['clientsTable', 'clusterTable', 'priorityQueue', 'recentInterviews'].forEach(id => {
            document.getElementById(id).innerHTML = '<div class="empty-state"><h3>Data unavailable</h3><p>' + escapeHtml(err.message) + '</p></div>';
        });
    }
}

// The rows of the current page; clamps the page when the list got shorter after a refresh.
function pageOf(key, items) {
    const size = PAGE_SIZE[key];
    const count = Math.max(1, Math.ceil(items.length / size));
    pages[key] = Math.min(Math.max(1, pages[key]), count);
    const start = (pages[key] - 1) * size;
    return {rows: items.slice(start, start + size), start};
}
function renderListPager(id, key, total, noun, render) {
    const el = document.getElementById(id);
    if (total <= PAGE_SIZE[key]) { el.innerHTML = ''; el.className = 'ov-pager'; return; }
    renderPager(el, {
        page: pages[key], pages: Math.ceil(total / PAGE_SIZE[key]), total, size: PAGE_SIZE[key], noun, sizes: false,
        onPage: page => { pages[key] = page; render(); },
    });
    el.classList.add('ov-pager');
}

function pct(part, total) { return total ? Math.round(part * 100 / total) : 0; }
function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
function clusterOf(key) { return overview.clusters.find(c => c.key === key); }
function tag(cluster, small) {
    return '<span class="cluster-tag' + (small ? ' is-small' : '') + '" title="' + escapeHtml(cluster.label) + '"><i style="background:' + CLUSTER_COLORS[cluster.key] + '"></i>' + escapeHtml(cluster.tag) + '</span>';
}
function critBar(score) {
    if (score == null) return '<span class="unset">Not set</span>';
    const critical = score >= overview.threshold;
    return '<span class="crit"><span class="crit-track"><span class="crit-fill' + (critical ? ' is-critical' : '') + '" style="width:' + score + '%"></span></span><span class="crit-value ' + (critical ? 'num-critical' : 'num-strong') + '">' + formatScore(score) + '</span></span>';
}
function shortDate(value) {
    return value ? new Date(value).toLocaleDateString(undefined, {day: '2-digit', month: 'short'}) : '—';
}

function renderStats() {
    const t = overview.totals;
    document.getElementById('statClients').textContent = t.clients;
    const clientNotes = [];
    if (t.clients_in_progress) clientNotes.push(t.clients_in_progress + ' with interviews in progress');
    clientNotes.push(t.clients_ready + ' ready for design');
    if (t.clients_designed) clientNotes.push(t.clients_designed + ' with design');
    document.getElementById('statClientsNote').textContent = clientNotes.join(' · ');
    document.getElementById('statSystems').textContent = t.systems;
    document.getElementById('statSystemsNote').textContent = 'Completed · ' + t.in_progress + ' more in progress';
    document.getElementById('statCritical').textContent = t.critical;
    document.getElementById('statCritical').classList.toggle('num-critical', t.critical > 0);
    document.getElementById('statCriticalNote').textContent = 'Criticality ' + overview.threshold + ' or higher';
    document.getElementById('statTodo').textContent = t.systems_to_act_on;
}

function renderClients() {
    const container = document.getElementById('clientsTable');
    const clients = overview.clients;
    renderListPager('clientsPager', 'clients', clients.length, 'clients', renderClients);
    if (!clients.length) {
        container.innerHTML = '<div class="empty-state"><h3>No clients yet</h3><p>Clients appear here once an interview starts</p></div>';
        return;
    }
    let html = '<table class="clients-table"><thead><tr><th>Client</th><th class="num">Systems</th><th class="num">Max criticality</th>' +
        '<th class="num hide-sm">Critical</th><th class="num hide-sm">To clarify</th><th class="num hide-sm">Completeness</th>' +
        '<th>Status</th><th class="num hide-sm">Last activity</th><th><span class="visually-hidden">Action</span></th></tr></thead><tbody>';
    pageOf('clients', clients).rows.forEach(c => {
        const name = c.company || 'Unknown client';
        const link = c.company ? interviewsLink({company: c.company}) : INTERVIEWS_URL;
        const status = CLIENT_STATUS[c.status];
        const open = c.open_points + c.owner_answers_pending_review;
        const designLink = CLIENTS_URL + '?' + new URLSearchParams({q: name});
        const action = c.status === 'ready'
            ? '<a class="btn btn-sm btn-primary" href="' + designLink + '">Solution Design</a>'
            : c.status === 'designed'
                ? '<a class="btn btn-sm" href="' + designLink + '">Solution Design</a>'
            : c.to_act_on
                ? '<a class="btn btn-sm" href="' + interviewsLink({company: name, status: 'completed', todo: 'any'}) + '">Review</a>'
                : '<a class="btn btn-sm" href="' + link + '">Interviews</a>';
        html += '<tr class="client-row" tabindex="0" data-href="' + escapeHtml(link) + '" aria-label="' + escapeHtml('Interviews of ' + name) + '">';
        html += '<td><div class="client-name"><a href="' + escapeHtml(link) + '">' + escapeHtml(name) + '</a></div><div class="client-tags">' +
            c.connectors.map(k => tag(clusterOf(k), true)).join('') + '</div></td>';
        html += '<td class="num"><div class="num-strong">' + c.systems + '</div>' + (c.in_progress ? '<div class="client-sub">+' + c.in_progress + ' in progress</div>' : '') + '</td>';
        html += '<td class="num">' + critBar(c.max_criticality) + '</td>';
        html += '<td class="num hide-sm ' + (c.critical ? 'num-critical' : '') + '">' + c.critical + '</td>';
        html += '<td class="num hide-sm">' + (open ? '<span class="num-strong">' + open + '</span>' : '<span class="unset">None</span>') + '</td>';
        html += '<td class="num hide-sm">' + (c.avg_completeness == null ? '—' : formatScore(c.avg_completeness) + '%') + '</td>';
        const notes = [];
        if (c.to_act_on) notes.push(plural(c.to_act_on, 'system', 'systems') + ' to act on');
        if (c.stalled) notes.push('<span class="warn-tag">' + c.stalled + ' stalled</span>');
        if (c.designs_outdated) notes.push('<span class="warn-tag">design outdated</span>');
        else if (c.last_design) notes.push('design ' + shortDay(c.last_design));
        html += '<td><span class="st-pill" data-status="' + c.status + '" title="' + escapeHtml(status.note) + '"><i></i>' + status.label + '</span>' +
            (notes.length ? '<div class="client-sub">' + notes.join(' · ') + '</div>' : '') + '</td>';
        const last = [c.last_interview, c.last_activity].filter(Boolean).sort().pop();
        html += '<td class="num hide-sm" title="' + escapeHtml(last ? new Date(last).toLocaleString() : '') + '">' + (last ? timeAgo(last) : '—') + '</td>';
        html += '<td class="num">' + action + '</td></tr>';
    });
    html += '</tbody></table>';
    container.innerHTML = html;
    container.querySelectorAll('tr.client-row').forEach(row => {
        row.addEventListener('click', e => { if (!e.target.closest('a, button')) location.href = row.dataset.href; });
        row.addEventListener('keydown', e => { if (e.target === row && e.key === 'Enter') location.href = row.dataset.href; });
    });
}

function renderActions() {
    const item = (n, href, title, note) => '<li><a href="' + href + '">' +
        '<span class="action-count' + (n ? '' : ' is-zero') + '">' + n + '</span><span class="action-title">' + title + '</span>' +
        '<span class="action-note">' + note + '</span></a></li>';
    document.getElementById('actionsList').innerHTML =
        ACTIONS.map(a => item(overview.actions[a.key] || 0, interviewsLink({status: 'completed', todo: a.key, sort: 'priority'}), a.title, a.note)).join('') +
        item(overview.totals.stalled, interviewsLink({status: 'stalled'}), 'Stalled interviews', 'In progress with no activity for ' + STALLED_DAYS + ' days or more') +
        item(overview.totals.designs_outdated, CLIENTS_URL, 'Designs out of date', 'The interview changed after its Solution Design was generated');
}

function renderClusters() {
    const total = overview.totals.systems;
    const used = overview.clusters.filter(c => c.systems);
    document.getElementById('clusterMeta').textContent = used.length + ' of ' + overview.clusters.length + ' connectors in use';
    document.getElementById('clusterBar').innerHTML = used.map(c =>
        '<span title="' + escapeHtml(c.label) + ': ' + c.systems + '" style="width:' + (c.systems * 100 / total) + '%;background:' + CLUSTER_COLORS[c.key] + '"></span>'
    ).join('');
    document.getElementById('clusterLegend').innerHTML = used.map(c =>
        '<span><i style="background:' + CLUSTER_COLORS[c.key] + '"></i>' + escapeHtml(c.label) + ' ' + pct(c.systems, total) + '%</span>'
    ).join('');

    let html = '<table class="cluster-table"><thead><tr><th>Connector</th><th></th><th class="num">Systems</th><th class="num hide-sm">Clients</th><th class="num hide-sm">In progress</th><th class="num">Critical</th><th class="num hide-sm">Avg criticality</th><th></th></tr></thead><tbody>';
    overview.clusters.forEach(c => {
        const pressed = clusterFilter === c.key;
        html += '<tr tabindex="0" role="button" aria-pressed="' + pressed + '" class="' + (c.systems ? '' : 'is-empty') + '" data-cluster="' + c.key + '" title="Filter the priority queue">';
        html += '<td>' + tag(c) + '</td>';
        html += '<td class="num-strong">' + escapeHtml(c.label) + '</td>';
        html += '<td class="num num-strong">' + c.systems + '</td>';
        html += '<td class="num hide-sm">' + c.companies + '</td>';
        html += '<td class="num hide-sm">' + c.in_progress + '</td>';
        html += '<td class="num ' + (c.critical ? 'num-critical' : '') + '">' + c.critical + '</td>';
        html += '<td class="num hide-sm">' + formatScore(c.avg_criticality) + '</td>';
        html += '<td class="num"><a class="btn btn-sm" href="' + interviewsLink({connector: c.key}) + '">Interviews</a></td>';
        html += '</tr>';
    });
    html += '</tbody></table>';
    const container = document.getElementById('clusterTable');
    container.innerHTML = html;
    container.querySelectorAll('tr[data-cluster]').forEach(row => {
        const toggle = () => setClusterFilter(clusterFilter === row.dataset.cluster ? null : row.dataset.cluster);
        row.addEventListener('click', e => { if (!e.target.closest('a')) toggle(); });
        row.addEventListener('keydown', e => { if (e.target === row && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); toggle(); } });
    });
}

function setClusterFilter(key) {
    clusterFilter = key;
    pages.queue = 1;
    renderClusters();
    renderQueue();
}

function renderQueue() {
    const items = overview.priority.filter(s => !clusterFilter || s.cluster === clusterFilter);
    const meta = document.getElementById('queueMeta');
    meta.innerHTML = clusterFilter
        ? escapeHtml(clusterOf(clusterFilter).label) + ' · ' + items.length +
          ' <button class="btn btn-sm" onclick="setClusterFilter(null)">Clear filter</button>'
        : 'Highest criticality first';
    const container = document.getElementById('priorityQueue');
    renderListPager('queuePager', 'queue', items.length, 'target systems', renderQueue);
    if (!items.length) {
        container.innerHTML = '<div class="empty-state"><h3>No target systems here yet</h3><p>Completed interviews appear in this queue</p></div>';
        return;
    }
    let html = '<table class="queue"><thead><tr><th>#</th><th>Target system</th><th class="hide-sm">Connector</th><th class="num">Criticality</th><th class="num hide-sm">Completeness</th><th></th></tr></thead><tbody>';
    const page = pageOf('queue', items);
    page.rows.forEach((s, i) => {
        html += '<tr class="row-link" tabindex="0" data-session-id="' + Number(s.id) + '" aria-label="' + escapeHtml('Open interview ' + [s.company, s.target_system].filter(Boolean).join(', ')) + '">';
        html += '<td class="queue-rank">' + String(page.start + i + 1).padStart(2, '0') + '</td>';
        const toClarify = s.open_points ? ' · ' + s.open_points + ' to clarify' : '';
        const ownerPending = s.owner_answers_pending_review ? ' · Owner answer to review' : '';
        const company = s.company
            ? '<a class="link-filter" href="' + interviewsLink({company: s.company}) + '" title="All interviews of this client">' + escapeHtml(s.company) + '</a>'
            : 'Unknown client';
        html += '<td><div class="queue-system">' + escapeHtml(s.target_system || 'Unnamed system') + '</div><div class="queue-company">' + company + escapeHtml(toClarify + ownerPending) + '</div></td>';
        html += '<td class="hide-sm">' + tag(clusterOf(s.cluster)) + '</td>';
        html += '<td class="num">' + critBar(s.criticality_score) + (s.criticality_score == null ? '' : suggestedTag(s)) + '</td>';
        html += '<td class="num hide-sm">' + (s.completeness_score == null ? '—' : formatScore(s.completeness_score) + '%') + '</td>';
        html += '<td class="num"><button class="btn btn-sm" onclick="openInterviewDetails(' + Number(s.id) + ')">' + ({manual: 'Open', suggested: 'Confirm'}[s.criticality_source] || 'Review') + '</button></td>';
        html += '</tr>';
    });
    html += '</tbody></table>';
    container.innerHTML = html;
}

// In-progress interviews first (latest activity first), then the completed ones, newest first.
function renderRecent() {
    const all = [
        ...overview.in_progress.map(s => ({...s, active: true})),
        ...[...overview.priority].sort((a, b) => (b.created_at || '').localeCompare(a.created_at || '')),
    ];
    const container = document.getElementById('recentInterviews');
    renderListPager('recentPager', 'recent', all.length, 'interviews', renderRecent);
    if (!all.length) {
        container.innerHTML = '<div class="empty-state"><h3>No interviews yet</h3></div>';
        return;
    }
    const rows = pageOf('recent', all).rows;
    const active = rows.filter(s => s.active);
    const completed = rows.filter(s => !s.active);
    const label = s => escapeHtml('Open interview ' + [s.company, s.target_system].filter(Boolean).join(', '));
    const who = s => '<div>' + escapeHtml(s.company || 'Unknown client') + '</div><div class="queue-company">' + escapeHtml(s.target_system || '') + '</div>';
    let html = '<table class="recent"><thead><tr><th>Client</th><th class="num">Progress / date</th></tr></thead><tbody>';
    active.forEach(s => {
        html += '<tr class="row-link" tabindex="0" data-thread-id="' + escapeHtml(s.thread_id).replace(/"/g, '&quot;') + '" aria-label="' + label(s) + '">' +
            '<td>' + who(s) + '</td><td class="num" title="' + escapeHtml(s.status_label) + '"><span class="progress-mini"><span style="width:' + s.progress + '%"></span></span>' + s.progress + '%' +
            '<div class="queue-company">' + (s.updated_at ? timeAgo(s.updated_at) : '') + stalledTag(s) + '</div></td></tr>';
    });
    completed.forEach(s => {
        html += '<tr class="row-link" tabindex="0" data-session-id="' + Number(s.id) + '" aria-label="' + label(s) + '">' +
            '<td>' + who(s) + '</td><td class="num">' + shortDate(s.created_at) + '</td></tr>';
    });
    container.innerHTML = html + '</tbody></table>';
}
</script>
{% endblock %}
'''

QUESTIONS_TEMPLATE = '''
{% extends base %}
{% block content %}
<style>
.q-toolbar { display: grid; gap: 12px; margin-bottom: 16px; }
.q-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.q-search { flex: 1; min-width: 240px; }
.q-select { width: auto; padding: 6px 28px 6px 10px; font-size: 13px; background-image: linear-gradient(45deg, transparent 50%, var(--text-muted) 50%), linear-gradient(135deg, var(--text-muted) 50%, transparent 50%); background-position: calc(100% - 14px) 50%, calc(100% - 10px) 50%; background-size: 4px 4px; background-repeat: no-repeat; }
.q-select-label { font-size: 12px; color: var(--text-muted); display: inline-flex; align-items: center; gap: 8px; }
.chip { height: 28px; padding: 0 10px; border-radius: 6px; border: 1px solid var(--border-color); background: transparent; color: var(--text-secondary); font: inherit; font-size: 12px; display: inline-flex; align-items: center; gap: 6px; cursor: pointer; transition: background-color 150ms var(--ease), color 150ms var(--ease); }
.chip:hover { background: var(--bg-hover); color: var(--text-primary); }
.chip[aria-pressed="true"] { background: var(--bg-raised); color: var(--text-primary); border-color: rgba(241,185,1,0.5); }
.chip i { width: 6px; height: 6px; border-radius: 50%; display: inline-block; }
.chip .count { font-family: var(--font-mono); color: var(--text-muted); }
.q-table td { vertical-align: top; }
.q-id { font-family: var(--font-mono); font-size: 12px; color: var(--text-muted); width: 56px; }
.q-text { color: var(--text-primary); line-height: 20px; min-width: 320px; }
.q-text mark { background: rgba(241,185,1,0.28); color: inherit; border-radius: 2px; padding: 0 1px; }
.q-crit { display: flex; align-items: center; gap: 8px; justify-content: flex-end; }
.q-crit-track { display: block; width: 64px; height: 4px; border-radius: 2px; background: var(--bg-raised); overflow: hidden; }
.q-crit-fill { display: block; height: 100%; background: var(--text-secondary); }
.q-crit-value { width: 28px; text-align: right; color: var(--text-primary); font-variant-numeric: tabular-nums; }
.q-unset { color: var(--text-muted); font-size: 12px; }
.q-actions { white-space: nowrap; text-align: right; }
.q-table th.num { text-align: right; }
@media (max-width: 800px) { .q-text { min-width: 220px; } .q-table .hide-sm { display: none; } }
</style>

<div class="card">
    <div class="card-header">
        <h2>Interview questions</h2>
        <div class="q-row">
            <span class="card-meta" id="questionCount"></span>
            <button class="btn btn-primary" onclick="openCreateModal()">Add question</button>
        </div>
    </div>
    <div class="q-toolbar">
        <div class="q-row">
            <input id="qSearch" type="search" class="form-control q-search" placeholder="Search" aria-label="Search questions">
            <label class="q-select-label">Criticality
                <select id="qCrit" class="form-control q-select">
                    <option value="all">All</option>
                    <option value="high">High (70–100)</option>
                    <option value="medium">Medium (40–69)</option>
                    <option value="low">Low (0–39)</option>
                    <option value="unset">Not set</option>
                </select>
            </label>
            <label class="q-select-label">Sort
                <select id="qSort" class="form-control q-select">
                    <option value="id">ID</option>
                    <option value="crit-desc">Criticality, high first</option>
                    <option value="crit-asc">Criticality, low first</option>
                    <option value="text">Question A–Z</option>
                </select>
            </label>
        </div>
        <div class="q-row" id="qTypes" role="group" aria-label="Filter by system type"></div>
    </div>
    <div class="table-container" id="questionsTable">
        <div class="empty-state"><h3>Loading</h3></div>
    </div>
    <div id="questionsPager"></div>
</div>

<div class="modal-overlay" id="questionModal">
    <div class="modal">
        <h2 id="modalTitle">Add question</h2>
        <form id="questionForm" onsubmit="saveQuestion(event)">
            <input type="hidden" id="questionId">
            <div class="form-group">
                <label for="questionText">Question</label>
                <textarea id="questionText" class="form-control" required></textarea>
            </div>
            <div class="form-group">
                <label for="questionSystemType">System type</label>
                <select id="questionSystemType" class="form-control">
                    <option value="Generic">Generic</option>
                    <option value="AD-Azure">AD-Azure</option>
                    <option value="Target DB">Target DB</option>
                    <option value="SAP">SAP</option>
                    <option value="LDAP">LDAP</option>
                </select>
            </div>
            <div class="form-group">
                <label for="questionCriticality">Criticality (0–100)</label>
                <input type="number" id="questionCriticality" class="form-control" min="0" max="100" step="1" placeholder="Not set">
            </div>
            <div style="display:flex;gap:12px;justify-content:flex-end;margin-top:24px;">
                <button type="button" class="btn" onclick="closeModal()">Cancel</button>
                <button type="submit" class="btn btn-primary">Save</button>
            </div>
        </form>
    </div>
</div>
{% endblock %}

{% block scripts %}
<script>
const Q_TYPES = [
    {value: 'Generic', dot: 'var(--cluster-generic)'},
    {value: 'AD-Azure', dot: 'var(--cluster-ad)'},
    {value: 'Target DB', dot: 'var(--cluster-db)'},
    {value: 'SAP', dot: 'var(--cluster-sap)'},
    {value: 'LDAP', dot: 'var(--cluster-ldap)'},
];
const Q_STATE_KEY = 'spike-admin:questions-view';
const qState = Object.assign(
    {query: '', type: 'all', crit: 'all', sort: 'id', page: 1, size: 25},
    (() => { try { return JSON.parse(localStorage.getItem(Q_STATE_KEY)) || {}; } catch (e) { return {}; } })()
);
let allQuestions = [];

document.addEventListener('DOMContentLoaded', () => {
    const search = document.getElementById('qSearch');
    search.value = qState.query;
    document.getElementById('qCrit').value = qState.crit;
    document.getElementById('qSort').value = qState.sort;
    let timer;
    search.addEventListener('input', () => {
        clearTimeout(timer);
        timer = setTimeout(() => setQuestionView({query: search.value.trim()}), 150);
    });
    document.getElementById('qCrit').addEventListener('change', e => setQuestionView({crit: e.target.value}));
    document.getElementById('qSort').addEventListener('change', e => setQuestionView({sort: e.target.value}, false));
    loadQuestions();
});

function setQuestionView(changes, resetPage = true) {
    Object.assign(qState, changes);
    if (resetPage) qState.page = 1;
    try { localStorage.setItem(Q_STATE_KEY, JSON.stringify(qState)); } catch (e) { /* view state is optional */ }
    renderQuestions();
}

function clearQuestionFilters() {
    document.getElementById('qSearch').value = '';
    document.getElementById('qCrit').value = 'all';
    setQuestionView({query: '', type: 'all', crit: 'all'});
}

async function loadQuestions() {
    try {
        const response = await fetch('/api/questions');
        if (!response.ok || response.redirected) throw new Error('Questions unavailable');
        allQuestions = await response.json();
        renderQuestions();
    } catch (err) {
        showToast('Failed to load questions: ' + err.message, 'error');
    }
}

function critBand(score) {
    if (score == null) return 'unset';
    return score >= 70 ? 'high' : score >= 40 ? 'medium' : 'low';
}

function highlight(text, query) {
    if (!query) return escapeHtml(text);
    const lower = text.toLocaleLowerCase(), needle = query.toLocaleLowerCase();
    let out = '', from = 0, at;
    while ((at = lower.indexOf(needle, from)) !== -1) {
        out += escapeHtml(text.slice(from, at)) + '<mark>' + escapeHtml(text.slice(at, at + needle.length)) + '</mark>';
        from = at + needle.length;
    }
    return out + escapeHtml(text.slice(from));
}

function renderTypeChips(base) {
    const counts = {all: base.length};
    base.forEach(q => { counts[q.system_type] = (counts[q.system_type] || 0) + 1; });
    const chip = (value, label, dot) =>
        '<button class="chip" type="button" aria-pressed="' + (qState.type === value) + '" data-type="' + escapeHtml(value) + '">' +
        (dot ? '<i style="background:' + dot + '"></i>' : '') + escapeHtml(label) +
        ' <span class="count">' + (counts[value] || 0) + '</span></button>';
    const el = document.getElementById('qTypes');
    el.innerHTML = chip('all', 'All types') + Q_TYPES.map(t => chip(t.value, t.value, t.dot)).join('');
    el.querySelectorAll('[data-type]').forEach(b => b.addEventListener('click', () => setQuestionView({type: b.dataset.type})));
}

function renderQuestions() {
    const query = qState.query.toLocaleLowerCase();
    // Type counts follow the other filters, so each chip says what you would get.
    const base = allQuestions.filter(q =>
        (!query || (q.question || '').toLocaleLowerCase().includes(query) || String(q.id) === query) &&
        (qState.crit === 'all' || critBand(q.criticality_score) === qState.crit));
    renderTypeChips(base);
    const items = base.filter(q => qState.type === 'all' || q.system_type === qState.type);

    const crit = q => q.criticality_score == null ? -1 : q.criticality_score;
    const sorters = {
        'id': (a, b) => a.id - b.id,
        'crit-desc': (a, b) => crit(b) - crit(a) || a.id - b.id,
        'crit-asc': (a, b) => (crit(a) < 0) - (crit(b) < 0) || crit(a) - crit(b) || a.id - b.id,
        'text': (a, b) => (a.question || '').trim().localeCompare((b.question || '').trim()),
    };
    items.sort(sorters[qState.sort] || sorters.id);

    const pages = Math.max(1, Math.ceil(items.length / qState.size));
    qState.page = Math.min(Math.max(1, qState.page), pages);
    const start = (qState.page - 1) * qState.size;
    const visible = items.slice(start, start + qState.size);
    const filtered = items.length !== allQuestions.length;
    document.getElementById('questionCount').textContent = filtered
        ? items.length + ' of ' + allQuestions.length + ' questions'
        : allQuestions.length + ' questions';

    const container = document.getElementById('questionsTable');
    if (!allQuestions.length) {
        container.innerHTML = '<div class="empty-state"><h3>No questions yet</h3><p>Add the first interview question</p></div>';
    } else if (!items.length) {
        container.innerHTML = '<div class="empty-state"><h3>No questions match these filters</h3><p><button class="btn btn-sm" onclick="clearQuestionFilters()">Clear filters</button></p></div>';
    } else {
        let html = '<table class="q-table"><thead><tr><th>ID</th><th>Question</th><th class="hide-sm">System type</th><th class="num">Criticality</th><th></th></tr></thead><tbody>';
        visible.forEach(q => {
            const badgeClass = q.system_type ? q.system_type.toLowerCase().replace(' ', '-') : 'generic';
            const score = q.criticality_score == null
                ? '<span class="q-unset">Not set</span>'
                : '<span class="q-crit"><span class="q-crit-track"><span class="q-crit-fill" style="width:' + q.criticality_score + '%"></span></span><span class="q-crit-value">' + q.criticality_score + '</span></span>';
            html += '<tr>';
            html += '<td class="q-id">' + q.id + '</td>';
            html += '<td class="q-text">' + highlight((q.question || '').trim(), qState.query) + '</td>';
            html += '<td class="hide-sm"><span class="badge badge-' + badgeClass + '">' + escapeHtml(q.system_type) + '</span></td>';
            html += '<td class="num">' + score + '</td>';
            html += '<td class="q-actions"><button class="btn btn-sm" onclick="editQuestion(' + q.id + ')">Edit</button> ';
            html += '<button class="btn btn-sm btn-danger" onclick="deleteQuestion(' + q.id + ')">Delete</button></td>';
            html += '</tr>';
        });
        container.innerHTML = html + '</tbody></table>';
    }
    renderPager(document.getElementById('questionsPager'), {
        page: qState.page, pages, total: items.length, size: qState.size, noun: 'questions',
        onPage: page => setQuestionView({page}, false),
        onSize: size => setQuestionView({size}),
    });
}

function openCreateModal() {
    document.getElementById('modalTitle').textContent = 'Add question';
    document.getElementById('questionId').value = '';
    document.getElementById('questionText').value = '';
    document.getElementById('questionSystemType').value = 'Generic';
    document.getElementById('questionCriticality').value = '';
    document.getElementById('questionModal').classList.add('active');
}

function closeModal() {
    document.getElementById('questionModal').classList.remove('active');
}

async function editQuestion(id) {
    try {
        const response = await fetch('/api/questions/' + id);
        const q = await response.json();
        document.getElementById('modalTitle').textContent = 'Edit question';
        document.getElementById('questionId').value = q.id;
        document.getElementById('questionText').value = q.question;
        document.getElementById('questionSystemType').value = q.system_type;
        document.getElementById('questionCriticality').value = q.criticality_score ?? '';
        document.getElementById('questionModal').classList.add('active');
    } catch (err) {
        showToast('Failed to load question: ' + err.message, 'error');
    }
}

async function saveQuestion(e) {
    e.preventDefault();
    const id = document.getElementById('questionId').value;
    const data = {
        question: document.getElementById('questionText').value,
        system_type: document.getElementById('questionSystemType').value,
        criticality_score: document.getElementById('questionCriticality').value
    };

    try {
        const url = id ? '/api/questions/' + id : '/api/questions';
        const method = id ? 'PUT' : 'POST';
        const response = await fetch(url, {
            method: method,
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(data)
        });
        if (!response.ok) {
            const body = await response.json().catch(() => ({}));
            throw new Error(body.error || 'Failed to save');
        }
        closeModal();
        loadQuestions();
        showToast(id ? 'Question updated' : 'Question created', 'success');
    } catch (err) {
        showToast('Failed to save question: ' + err.message, 'error');
    }
}

async function deleteQuestion(id) {
    if (!confirm('Are you sure you want to delete this question?')) return;
    try {
        const response = await fetch('/api/questions/' + id, {method: 'DELETE'});
        if (!response.ok) throw new Error('Failed to delete');
        loadQuestions();
        showToast('Question deleted', 'success');
    } catch (err) {
        showToast('Failed to delete question: ' + err.message, 'error');
    }
}
</script>
{% endblock %}
'''

INTERVIEWS_TEMPLATE = '''
{% extends base %}
{% block content %}
<style>
.if-bar { display: grid; gap: 12px; }
.if-row { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; }
.if-search { flex: 1; min-width: 240px; }
.if-label { font-size: 12px; color: var(--text-muted); display: inline-flex; align-items: center; gap: 8px; }
.if-select { width: auto; max-width: 240px; padding: 6px 10px; font-size: 13px; }
.if-seg { display: inline-flex; border: 1px solid var(--border-color); border-radius: 8px; overflow: hidden; }
.if-seg button { background: transparent; border: 0; border-right: 1px solid var(--border-color); color: var(--text-secondary); font: inherit; font-size: 12px; padding: 6px 12px; cursor: pointer; }
.if-seg button:last-child { border-right: 0; }
.if-seg button[aria-pressed="true"] { background: var(--bg-raised); color: var(--text-primary); }
.if-check { font-size: 12px; color: var(--text-secondary); display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.if-summary { font-size: 12px; color: var(--text-muted); display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.if-summary:empty { display: none; }
.if-chip { display: inline-flex; align-items: center; gap: 6px; height: 24px; padding: 0 4px 0 8px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-raised); color: var(--text-secondary); }
.if-chip button { background: none; border: 0; color: var(--text-muted); font-size: 15px; line-height: 1; cursor: pointer; padding: 0 4px; }
.if-chip button:hover { color: var(--text-primary); }
.if-company { color: var(--text-primary); font-weight: 500; }
.if-sub { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.if-badge { border: 0; cursor: pointer; font: inherit; }
.if-badge:hover { filter: brightness(1.15); }
.if-actions { white-space: nowrap; text-align: right; }
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
@media (max-width: 800px) { .if-select { max-width: none; } }
</style>

<div class="card">
    <div class="if-bar" role="search" aria-label="Filter interviews">
        <div class="if-row">
            <input id="ifQuery" type="search" class="form-control if-search" placeholder="Search client or target system" aria-label="Search client or target system">
            <div class="if-seg" role="group" aria-label="Status" id="ifStatus">
                <button type="button" data-status="all">All</button>
                <button type="button" data-status="in_progress">In progress</button>
                <button type="button" data-status="stalled" title="In progress, no activity for {{ stalled_days }} days or more">Stalled</button>
                <button type="button" data-status="completed">Completed</button>
            </div>
        </div>
        <div class="if-row">
            <label class="if-label">Client <select id="ifCompany" class="form-control if-select"><option value="">All clients</option></select></label>
            <label class="if-label">Connector <select id="ifConnector" class="form-control if-select"><option value="">All connectors</option></select></label>
            <label class="if-label">Criticality
                <select id="ifCrit" class="form-control if-select">
                    <option value="">Any</option>
                    <option value="high">High ({{ threshold }}–100)</option>
                    <option value="medium">Medium (40–{{ threshold - 1 }})</option>
                    <option value="low">Low (0–39)</option>
                    <option value="unset">Not set</option>
                </select>
            </label>
            <label class="if-label">To do
                <select id="ifTodo" class="form-control if-select">
                    <option value="">Anything</option>
                    <option value="any">Any action</option>
                    <option value="review">Answers to review</option>
                    <option value="confirm">Criticality to confirm</option>
                    <option value="owner">Owner answers to review</option>
                    <option value="clarify">Points to clarify</option>
                </select>
            </label>
            <label class="if-label">Sort
                <select id="ifSort" class="form-control if-select">
                    <option value="date">Newest first</option>
                    <option value="priority">Priority (criticality)</option>
                    <option value="company">Client A–Z</option>
                    <option value="target">Target system A–Z</option>
                </select>
            </label>
        </div>
        <div class="if-summary" id="ifSummary" aria-live="polite"></div>
    </div>
</div>

<div class="card" id="activeCard">
    <div class="card-header">
        <h2>In progress</h2>
        <span class="card-meta" id="inProgressCount"></span>
    </div>
    <div class="table-container" id="inProgressTable"><div class="empty-state">Loading</div></div>
    <div id="activePager"></div>
</div>
<div class="card" id="completedCard">
    <div class="card-header">
        <h2>Completed interviews</h2>
        <span class="card-meta" id="sessionCount"></span>
    </div>
    <div class="table-container" id="sessionsTable"><div class="empty-state"><h3>Loading</h3></div></div>
    <div id="completedPager"></div>
</div>
{% endblock %}

{% block scripts %}
<script>
// Filters live in the URL, so a filtered list can be linked from other pages and survives a reload.
const IF_KEYS = ['q', 'company', 'connector', 'crit', 'todo', 'status', 'sort'];
const IF_DEFAULTS = {q: '', company: '', connector: '', crit: '', todo: '', status: 'all', sort: 'date'};
const ifState = Object.assign({}, IF_DEFAULTS);
let ifFacets = {companies: [], connectors: []};
let loadingSessions = false;
let reloadQueued = false;
const interviewPages = {active: 1, completed: 1};
const interviewPageSizes = {active: 10, completed: 10};
window.onInterviewChanged = () => loadSessions();

document.addEventListener('DOMContentLoaded', async () => {
    const params = new URLSearchParams(location.search);
    IF_KEYS.forEach(k => { if (params.get(k)) ifState[k] = params.get(k); });
    if (params.get('attention') === '1' && !ifState.todo) ifState.todo = 'any';  // older links
    if (!['all', 'in_progress', 'stalled', 'completed'].includes(ifState.status)) ifState.status = 'all';
    await loadFacets();
    syncControls();
    let timer;
    document.getElementById('ifQuery').addEventListener('input', e => {
        clearTimeout(timer);
        timer = setTimeout(() => setFilters({q: e.target.value.trim()}), 250);
    });
    document.getElementById('ifCompany').addEventListener('change', e => setFilters({company: e.target.value}));
    document.getElementById('ifConnector').addEventListener('change', e => setFilters({connector: e.target.value}));
    document.getElementById('ifCrit').addEventListener('change', e => setFilters({crit: e.target.value}));
    document.getElementById('ifSort').addEventListener('change', e => setFilters({sort: e.target.value}));
    document.getElementById('ifTodo').addEventListener('change', e => setFilters({todo: e.target.value}));
    document.querySelectorAll('#ifStatus [data-status]').forEach(b => b.addEventListener('click', () => setFilters({status: b.dataset.status})));
    loadSessions();
});
setInterval(() => { if (!document.hidden) loadSessions(); }, 5000);

async function loadFacets() {
    try {
        const response = await fetch('/api/interviews/facets');
        if (!response.ok || response.redirected) throw new Error('Filters unavailable');
        ifFacets = await response.json();
    } catch (err) {
        showToast(err.message, 'error');
    }
    const names = [...ifFacets.companies];
    // A client from a link may not be in the list: keep it selectable.
    if (ifState.company && !names.some(n => n.toLocaleLowerCase() === ifState.company.toLocaleLowerCase())) names.unshift(ifState.company);
    document.getElementById('ifCompany').innerHTML = '<option value="">All clients</option>' +
        names.map(n => '<option value="' + escapeHtml(n) + '">' + escapeHtml(n) + '</option>').join('');
    document.getElementById('ifConnector').innerHTML = '<option value="">All connectors</option>' +
        ifFacets.connectors.map(c => '<option value="' + c.key + '">' + escapeHtml(c.label) + '</option>').join('');
}

function syncControls() {
    document.getElementById('ifQuery').value = ifState.q;
    const company = document.getElementById('ifCompany');
    const match = [...company.options].find(o => o.value.toLocaleLowerCase() === ifState.company.toLocaleLowerCase());
    company.value = match ? match.value : '';
    if (match && match.value) ifState.company = match.value;  // show the client as it is written, not as typed in a link
    document.getElementById('ifConnector').value = ifState.connector;
    document.getElementById('ifCrit').value = ifState.crit;
    document.getElementById('ifSort').value = ifState.sort;
    document.getElementById('ifTodo').value = ifState.todo;
    document.querySelectorAll('#ifStatus [data-status]').forEach(b => b.setAttribute('aria-pressed', b.dataset.status === ifState.status));
}

function setFilters(changes) {
    Object.assign(ifState, changes);
    interviewPages.active = interviewPages.completed = 1;
    const url = new URL(location.href);
    url.searchParams.delete('attention');
    IF_KEYS.forEach(k => {
        if (ifState[k] && ifState[k] !== IF_DEFAULTS[k]) url.searchParams.set(k, ifState[k]);
        else url.searchParams.delete(k);
    });
    history.replaceState(history.state, '', url);
    syncControls();
    loadSessions();
}

function clearFilters() {
    setFilters(Object.assign({}, IF_DEFAULTS));
}

function filterQuery() {
    const params = new URLSearchParams();
    ['q', 'company', 'connector', 'crit', 'todo', 'sort'].forEach(k => { if (ifState[k]) params.set(k, ifState[k]); });
    return params.toString();
}

// Criticality and open points exist only once an interview is completed.
function completedOnly() { return !!(ifState.crit || ifState.todo); }

function connectorFor(systemType) {
    return ifFacets.connectors.find(c => c.system_types.includes(systemType));
}

function renderSummary(activeTotal, completedTotal) {
    const chips = [];
    const chip = (text, key) => chips.push('<span class="if-chip">' + escapeHtml(text) +
        '<button type="button" data-clear="' + key + '" aria-label="Remove filter ' + escapeHtml(text) + '">&times;</button></span>');
    if (ifState.q) chip('“' + ifState.q + '”', 'q');
    if (ifState.company) chip('Client: ' + ifState.company, 'company');
    if (ifState.connector) chip('Connector: ' + (ifFacets.connectors.find(c => c.key === ifState.connector)?.label || ifState.connector), 'connector');
    if (ifState.crit) chip('Criticality: ' + document.querySelector('#ifCrit option[value="' + ifState.crit + '"]').textContent, 'crit');
    if (ifState.todo) chip('To do: ' + document.querySelector('#ifTodo option[value="' + ifState.todo + '"]').textContent, 'todo');
    const el = document.getElementById('ifSummary');
    if (!chips.length) { el.innerHTML = ''; return; }
    const shown = [];
    if (activeTotal != null) shown.push(activeTotal + ' in progress');
    if (completedTotal != null) shown.push(completedTotal + ' completed');
    if (completedOnly() && ifState.status !== 'completed') shown.push('criticality and actions only apply to completed interviews');
    el.innerHTML = chips.join('') + '<span>' + escapeHtml(shown.join(' · ')) + '</span>' +
        '<button type="button" class="btn btn-sm" onclick="clearFilters()">Clear filters</button>';
    el.querySelectorAll('[data-clear]').forEach(b => b.addEventListener('click', () => setFilters({[b.dataset.clear]: IF_DEFAULTS[b.dataset.clear]})));
}

function renderInterviewPager(group, data) {
    interviewPages[group] = data.page;
    renderPager(document.getElementById(group + 'Pager'), {
        page: data.page, pages: data.pages, total: data.total, size: data.page_size, noun: 'interviews',
        onPage: page => { interviewPages[group] = page; loadSessions(); },
        onSize: size => { interviewPageSizes[group] = size; interviewPages[group] = 1; loadSessions(); },
    });
}

function formatDate(value) {
    return value ? new Date(value).toLocaleDateString(undefined, {year: 'numeric', month: 'short', day: 'numeric'}) : '—';
}
function companyCell(company, placeholder) {
    if (!company) return '<span class="score-unset">' + placeholder + '</span>';
    return '<button type="button" class="link-filter if-company" data-company="' + escapeHtml(company) +
        '" title="Show only this client" onclick="setFilters({company: this.dataset.company})">' + escapeHtml(company) + '</button>';
}
function connectorCell(systemType, placeholder) {
    if (!systemType) return '<span class="score-unset">' + placeholder + '</span>';
    const badgeClass = systemType.toLowerCase().replace(' ', '-');
    const connector = connectorFor(systemType);
    if (!connector) return '<span class="badge badge-' + badgeClass + '">' + escapeHtml(systemType) + '</span>';
    return '<button type="button" class="badge badge-' + badgeClass + ' if-badge" data-connector="' + connector.key +
        '" title="Show only ' + escapeHtml(connector.label) + '" onclick="setFilters({connector: this.dataset.connector})">' + escapeHtml(systemType) + '</button>';
}
function emptyRows(message) {
    const filtered = ['q', 'company', 'connector', 'crit', 'todo'].some(k => ifState[k]);
    return filtered
        ? '<div class="empty-state"><h3>No interviews match these filters</h3><p><button class="btn btn-sm" onclick="clearFilters()">Clear filters</button></p></div>'
        : '<div class="empty-state">' + message + '</div>';
}

// The list refreshes every few seconds: keep keyboard focus on the same row.
function focusedRowSelector() {
    const row = document.activeElement?.closest?.('.row-link');
    if (!row) return null;
    return row.dataset.threadId
        ? '.row-link[data-thread-id="' + CSS.escape(row.dataset.threadId) + '"]'
        : '.row-link[data-session-id="' + CSS.escape(row.dataset.sessionId) + '"]';
}

async function loadSessions() {
    if (loadingSessions) { reloadQueued = true; return; }
    loadingSessions = true;
    const showActive = ifState.status !== 'completed';
    const showCompleted = ifState.status === 'all' || ifState.status === 'completed';
    const query = filterQuery();
    const activeQuery = ifState.status === 'stalled' ? (query ? query + '&' : '') + 'stalled=1' : query;
    try {
        const [completedPage, activePage] = await Promise.all([
            showCompleted ? fetchPage('/api/sessions', 'completed', query) : null,
            showActive && !completedOnly() ? fetchPage('/api/interviews/in-progress', 'active', activeQuery) : null,
        ]);
        const focus = focusedRowSelector();
        document.getElementById('activeCard').hidden = !showActive;
        document.getElementById('completedCard').hidden = !showCompleted;
        if (activePage) renderActive(activePage);
        else if (showActive) {
            document.getElementById('inProgressCount').textContent = '';
            document.getElementById('activePager').innerHTML = '';
            document.getElementById('inProgressTable').innerHTML = '<div class="empty-state">Criticality and admin actions exist once an interview is completed. Remove those filters to see interviews in progress.</div>';
        }
        if (completedPage) renderCompleted(completedPage);
        renderSummary(activePage ? activePage.total : null, completedPage ? completedPage.total : null);
        if (focus) document.querySelector(focus)?.focus();
    } catch (err) {
        showToast('Failed to load interviews: ' + err.message, 'error');
    } finally {
        loadingSessions = false;
        if (reloadQueued) { reloadQueued = false; loadSessions(); }
    }
}

async function fetchPage(endpoint, group, query) {
    const response = await fetch(endpoint + '?page=' + interviewPages[group] + '&page_size=' + interviewPageSizes[group] + (query ? '&' + query : ''));
    if (!response.ok || response.redirected) throw new Error('Unable to load interviews. Please check your login.');
    return response.json();
}

function designCell(s) {
    if (!s.design_generated_at) return '<span class="score-unset">Not generated</span>';
    const when = '<span title="' + escapeHtml(new Date(s.design_generated_at).toLocaleString()) + '">' + formatDate(s.design_generated_at) + '</span>';
    return s.design_outdated
        ? when + ' <span class="warn-tag" title="An owner answer or the answer review changed after the design was generated">outdated</span>'
        : '<span class="ok-tag">' + when + '</span>';
}

function rowLabel(s, fallback) {
    return escapeHtml('Open interview ' + ([s.company, s.target_system].filter(Boolean).join(', ') || fallback));
}

function renderActive(page) {
    renderInterviewPager('active', page);
    document.getElementById('inProgressCount').textContent = page.total + ' in progress';
    if (!page.items.length) {
        document.getElementById('inProgressTable').innerHTML = emptyRows('No interviews in progress');
        return;
    }
    let html = '<table><thead><tr><th>Client</th><th>Target system</th><th>Connector</th><th class="hide-sm">User</th><th class="hide-sm">Status</th><th>Progress</th><th>Last activity</th><th><span class="visually-hidden">Action</span></th></tr></thead><tbody>';
    page.items.forEach(s => {
        const thread = escapeHtml(s.thread_id).replace(/"/g, '&quot;');
        html += '<tr class="row-link" tabindex="0" data-thread-id="' + thread + '" aria-label="' + rowLabel(s, 'in progress') + '">';
        html += '<td>' + companyCell(s.company, 'Not entered yet') + '</td>';
        html += '<td>' + (s.target_system ? escapeHtml(s.target_system) : '<span class="score-unset">Not entered yet</span>') + '</td>';
        html += '<td>' + connectorCell(s.system_type, 'Not selected yet') + '</td>';
        html += '<td class="hide-sm">' + escapeHtml(s.owner) + '</td>';
        html += '<td class="hide-sm">' + escapeHtml(s.status_label) + '</td>';
        html += '<td style="min-width:130px"><div>' + s.progress + '%</div><progress aria-label="Questionnaire completion" max="100" value="' + s.progress + '" style="width:100%;accent-color:var(--accent-primary)"></progress></td>';
        html += '<td style="white-space:nowrap">' + (s.updated_at
            ? '<span title="' + escapeHtml(new Date(s.updated_at).toLocaleString()) + '">' + timeAgo(s.updated_at) + '</span>'
            : '<span class="score-unset">Unknown</span>') + stalledTag(s) + '</td>';
        html += '<td class="if-actions"><button class="btn btn-sm" data-thread-id="' + thread + '" onclick="openInterviewDetails(this.dataset.threadId, true)">Open</button></td></tr>';
    });
    document.getElementById('inProgressTable').innerHTML = html + '</tbody></table>';
}

function renderCompleted(page) {
    renderInterviewPager('completed', page);
    document.getElementById('sessionCount').textContent = page.total + ' completed';
    if (!page.items.length) {
        document.getElementById('sessionsTable').innerHTML = emptyRows('<h3>No interviews yet</h3><p>Interviews appear here once users complete the onboarding.</p>');
        return;
    }
    let html = '<table><thead><tr><th>Client</th><th>Target system</th><th>Connector</th><th class="num">Completeness</th><th class="num">Criticality</th><th class="hide-sm">Date</th><th class="hide-sm">Solution Design</th><th><span class="visually-hidden">Action</span></th></tr></thead><tbody>';
    page.items.forEach(s => {
        const attention = [];
        if (s.open_points) attention.push(s.open_points + ' to clarify');
        if (s.owner_answers_pending_review) attention.push('Owner answer to review');
        html += '<tr class="row-link" tabindex="0" data-session-id="' + Number(s.id) + '" aria-label="' + rowLabel(s, 'completed') + '">';
        html += '<td>' + companyCell(s.company, 'Unknown client') + '</td>';
        html += '<td>' + escapeHtml(s.target_system || 'Unnamed system') + (attention.length ? '<div class="if-sub">' + escapeHtml(attention.join(' · ')) + '</div>' : '') + '</td>';
        html += '<td>' + connectorCell(s.system_type, 'Not set') + '</td>';
        html += '<td class="num score-cell">' + formatScore(s.completeness_score) + (s.completeness_score == null ? '' : '%') + '</td>';
        html += '<td class="num score-cell">' + (s.effective_criticality == null ? '<span class="score-unset">Not set</span>' : formatScore(s.effective_criticality) + suggestedTag(s)) + '</td>';
        html += '<td class="hide-sm">' + formatDate(s.created_at) + '</td>';
        html += '<td class="hide-sm">' + designCell(s) + '</td>';
        html += '<td class="if-actions"><button class="btn btn-sm" onclick="openInterviewDetails(' + Number(s.id) + ')">Open</button></td>';
        html += '</tr>';
    });
    document.getElementById('sessionsTable').innerHTML = html + '</tbody></table>';
}
</script>
{% endblock %}
'''

CLIENTS_TEMPLATE = '''
{% extends base %}
{% block content %}
<style>
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
.cl-intro { display: flex; align-items: flex-end; justify-content: space-between; gap: 24px; margin-bottom: 20px; }
.cl-intro p { color: var(--text-secondary); font-size: 13px; line-height: 20px; max-width: 640px; }
.cl-search { width: 280px; }
.cl-list { display: grid; gap: 16px; }
.cl-client { background: var(--bg-card); border: 1px solid var(--border-color); border-radius: 12px; overflow: hidden; }
.cl-head { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 18px 20px; border-bottom: 1px solid var(--border-color); }
.cl-name a { color: inherit; }
.cl-name { font-size: 16px; line-height: 24px; font-weight: 500; color: var(--text-primary); }
.cl-meta { margin-top: 2px; display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; font-size: 12px; color: var(--text-muted); }
.cl-meta .cluster-tag { min-width: 0; height: 20px; font-size: 11px; }
.cl-actions { display: flex; align-items: center; gap: 12px; flex-shrink: 0; }
.cl-hint { font-size: 12px; color: var(--text-muted); white-space: nowrap; }
.cl-table { width: 100%; border-collapse: collapse; table-layout: fixed; }
/* Same column widths in every client card, so the columns line up down the page. */
.cl-table th:nth-child(2) { width: 104px; } .cl-table th:nth-child(3) { width: 128px; } .cl-table th:nth-child(4) { width: 120px; }
.cl-table th:nth-child(5) { width: 150px; } .cl-table th:nth-child(6) { width: 104px; } .cl-table th:nth-child(7) { width: 136px; } .cl-table th:nth-child(8) { width: 168px; }
.cl-system { overflow-wrap: anywhere; }
.cl-table th { text-align: left; font-weight: 400; font-size: 12px; color: var(--text-muted); padding: 10px 20px; border-bottom: 1px solid var(--border-color); }
.cl-table td { padding: 12px 20px; border-bottom: 1px solid var(--border-color); font-size: 13px; color: var(--text-secondary); vertical-align: middle; }
.cl-table tr:last-child td { border-bottom: 0; }
.cl-table tbody tr { transition: background-color 150ms var(--ease); }
.cl-table tbody tr:hover { background: var(--bg-hover); }
.cl-table .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.cl-table .act { text-align: right; width: 1%; white-space: nowrap; }
.cl-system { color: var(--text-primary); font-weight: 500; }
.cl-open { color: var(--text-primary); }
.cl-none { color: var(--text-muted); }
.cl-critical { color: var(--accent-danger); }
.cluster-tag { display: inline-flex; align-items: center; gap: 6px; min-width: 56px; height: 22px; padding: 0 8px; border-radius: 6px; border: 1px solid var(--border-color); background: var(--bg-raised); font-family: var(--font-mono); font-size: 12px; color: var(--text-secondary); }
.cluster-tag i { width: 6px; height: 6px; border-radius: 50%; display: inline-block; }
.btn[aria-busy="true"] { cursor: progress; opacity: 0.75; }
.btn .spinner { width: 12px; height: 12px; border-radius: 50%; border: 1.5px solid currentColor; border-right-color: transparent; animation: cl-spin 700ms linear infinite; }
@keyframes cl-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .btn .spinner { animation-duration: 2s; } }
@media (max-width: 800px) {
    .cl-intro, .cl-head { flex-direction: column; align-items: stretch; }
    .cl-search { width: 100%; }
    .cl-table .hide-sm { display: none; }
    .cl-table th, .cl-table td { padding-left: 14px; padding-right: 14px; }
    .cl-table th:nth-child(2) { width: 72px; } .cl-table th:nth-child(5) { width: 120px; } .cl-table th:nth-child(8) { width: 132px; }
}
</style>

<div class="cl-intro">
    <p>Generate the Solution Design of one target system, or one document per client that covers all of its target systems. Open points from the answer review are listed at the end of each design.</p>
    <input id="clientSearch" type="search" class="form-control cl-search" placeholder="Search clients or systems" aria-label="Search clients or target systems">
</div>
<div class="card-meta" id="clientCount" style="margin-bottom:12px">Loading</div>
<div id="clientsContainer" class="cl-list">
    <div class="card"><div class="empty-state"><h3>Loading clients</h3></div></div>
</div>
{% endblock %}

{% block scripts %}
<script>
const CL_CLUSTERS = {
    'AD-Azure': {tag: 'AD', color: 'var(--cluster-ad)'},
    'SAP': {tag: 'SAP', color: 'var(--cluster-sap)'},
    'Target DB': {tag: 'DB', color: 'var(--cluster-db)'},
    'LDAP': {tag: 'LDAP', color: 'var(--cluster-ldap)'},
};
const CL_THRESHOLD = {{ threshold }};
let clientSessions = [];
window.onInterviewChanged = () => loadClients();
const INTERVIEWS_URL = "{{ url_for('interviews_page') }}";

document.addEventListener('DOMContentLoaded', () => {
    let timer;
    const search = document.getElementById('clientSearch');
    search.value = new URLSearchParams(location.search).get('q') || '';
    search.addEventListener('input', () => {
        clearTimeout(timer);
        timer = setTimeout(() => {
            const url = new URL(location.href);
            if (search.value.trim()) url.searchParams.set('q', search.value.trim()); else url.searchParams.delete('q');
            history.replaceState(history.state, '', url);
            renderClients();
        }, 120);
    });
    loadClients();
});

function connectorTag(systemType) {
    const c = CL_CLUSTERS[systemType] || {tag: 'GEN', color: 'var(--cluster-generic)'};
    return '<span class="cluster-tag" title="' + escapeHtml(systemType || 'Generic') + '"><i style="background:' + c.color + '"></i>' + c.tag + '</span>';
}

function formatDate(value) {
    return value ? new Date(value).toLocaleDateString(undefined, {year: 'numeric', month: 'short', day: 'numeric'}) : '—';
}

async function loadClients() {
    try {
        const response = await fetch('/api/sessions');
        if (!response.ok || response.redirected) throw new Error('Interviews unavailable');
        clientSessions = await response.json();
        renderClients();
    } catch (err) {
        document.getElementById('clientCount').textContent = '';
        document.getElementById('clientsContainer').innerHTML = '<div class="card"><div class="empty-state"><h3>Clients unavailable</h3><p>' + escapeHtml(err.message) + '</p></div></div>';
    }
}

function renderClients() {
    const query = document.getElementById('clientSearch').value.trim().toLocaleLowerCase();
    const grouped = new Map();
    clientSessions.forEach(s => {
        const company = s.company || 'Unknown client';
        if (!grouped.has(company)) grouped.set(company, []);
        grouped.get(company).push(s);
    });
    const companies = [...grouped.keys()].sort((a, b) => a.localeCompare(b));
    const visible = companies.filter(company => !query || company.toLocaleLowerCase().includes(query) ||
        grouped.get(company).some(s => (s.target_system || '').toLocaleLowerCase().includes(query)));

    const systems = clientSessions.length;
    document.getElementById('clientCount').textContent = companies.length + (companies.length === 1 ? ' client' : ' clients') +
        ' · ' + systems + (systems === 1 ? ' target system' : ' target systems') +
        (query ? ' · ' + visible.length + ' shown' : '');

    const container = document.getElementById('clientsContainer');
    if (!companies.length) {
        container.innerHTML = '<div class="card"><div class="empty-state"><h3>No clients yet</h3><p>Clients appear here once an interview is completed</p></div></div>';
        return;
    }
    if (!visible.length) {
        container.innerHTML = '<div class="card"><div class="empty-state"><h3>No client matches this search</h3></div></div>';
        return;
    }
    container.innerHTML = visible.map(company => clientCard(company, grouped.get(company))).join('');
}

function clientCard(company, sessions) {
    sessions = [...sessions].sort((a, b) => (a.system_type || '').localeCompare(b.system_type || '') ||
        (a.target_system || '').localeCompare(b.target_system || ''));
    const types = [...new Set(sessions.map(s => s.system_type))];
    const latest = sessions.map(s => s.created_at).filter(Boolean).sort().pop();
    const many = sessions.length > 1;
    let html = '<section class="cl-client" aria-label="' + escapeHtml(company) + '">';
    const companyLink = company === 'Unknown client' ? escapeHtml(company)
        : '<a class="link-filter" href="' + INTERVIEWS_URL + '?' + new URLSearchParams({company}).toString() + '" title="All interviews of this client, in progress included">' + escapeHtml(company) + '</a>';
    html += '<div class="cl-head"><div><div class="cl-name">' + companyLink + '</div>';
    html += '<div class="cl-meta">' + types.map(connectorTag).join('') + '<span>' + sessions.length +
        (many ? ' target systems' : ' target system') + ' · last interview ' + formatDate(latest) + '</span></div></div>';
    if (many) {
        html += '<div class="cl-actions"><span class="cl-hint">One document, ' + sessions.length + ' chapters</span>' +
            '<button class="btn btn-primary btn-sm" data-company="' + escapeHtml(company) + '" onclick="generateAllSolutionDesigns(this.dataset.company, this)">Generate combined design</button></div>';
    }
    html += '</div>';
    html += '<table class="cl-table"><thead><tr><th>Target system</th><th>Connector</th><th class="hide-sm">Interview</th>' +
        '<th class="num hide-sm">Completeness</th><th class="num">Criticality</th><th class="num hide-sm">To clarify</th><th class="hide-sm">Solution Design</th><th class="act"><span class="visually-hidden">Action</span></th></tr></thead><tbody>';
    sessions.forEach(s => {
        const crit = s.effective_criticality;
        const critHtml = crit == null ? '<span class="cl-none">Not set</span>'
            : '<span class="' + (crit >= CL_THRESHOLD ? 'cl-critical' : 'cl-open') + '">' + formatScore(crit) + '</span>' + suggestedTag(s);
        const open = s.owner_answers_pending_review ? '<span class="cl-open">Owner answer to review</span>'
            : s.open_points == null ? '<span class="cl-none">Not reviewed</span>'
            : s.open_points ? '<span class="cl-open">' + s.open_points + '</span>' : '<span class="cl-none">None</span>';
        html += '<tr class="row-link" tabindex="0" data-session-id="' + Number(s.id) + '" aria-label="' + escapeHtml('Open interview ' + (s.target_system || 'Unnamed system')) + '">';
        html += '<td class="cl-system">' + escapeHtml(s.target_system || 'Unnamed system') + '</td>';
        html += '<td>' + connectorTag(s.system_type) + '</td>';
        html += '<td class="hide-sm">' + formatDate(s.created_at) + '</td>';
        html += '<td class="num hide-sm">' + (s.completeness_score == null ? '<span class="cl-none">—</span>' : formatScore(s.completeness_score) + '%') + '</td>';
        html += '<td class="num">' + critHtml + '</td>';
        html += '<td class="num hide-sm">' + open + '</td>';
        const designed = s.design_generated_at ? formatDate(s.design_generated_at) : null;
        html += '<td class="hide-sm">' + (!designed ? '<span class="cl-none">Not generated</span>'
            : s.design_outdated ? designed + ' <span class="warn-tag" title="An owner answer or the answer review changed after the design was generated">outdated</span>'
            : '<span class="ok-tag">' + designed + '</span>') + '</td>';
        html += '<td class="act"><button class="btn btn-sm" onclick="generateSolutionDesign(' + Number(s.id) + ', this)">' + (many ? 'Generate' : 'Generate design') + '</button></td>';
        html += '</tr>';
    });
    return html + '</tbody></table></section>';
}

function downloadName(response, fallback) {
    const disposition = response.headers.get('Content-Disposition') || '';
    const star = disposition.match(/filename\\*=UTF-8''([^;]+)/i);
    if (star) return decodeURIComponent(star[1]);
    const plain = disposition.match(/filename="?([^";]+)"?/i);
    return plain ? plain[1] : fallback;
}

async function runGeneration(btn, busyLabel, request, fallbackName) {
    if (btn.getAttribute('aria-busy') === 'true') return;
    const original = btn.innerHTML;
    btn.setAttribute('aria-busy', 'true');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner" aria-hidden="true"></span>' + busyLabel;
    try {
        const response = await request();
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.error || 'Generation failed');
        }
        const name = downloadName(response, fallbackName);
        const facts = response.headers.get('X-Interview-Facts');
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement('a');
        link.href = url;
        link.download = name;
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
        showToast('Downloaded ' + name + (facts ? ' · interview facts included: ' + facts : ''), 'success');
        loadClients();  // show the new generation date
    } catch (err) {
        showToast('Solution design not generated: ' + err.message, 'error');
    } finally {
        btn.innerHTML = original;
        btn.disabled = false;
        btn.removeAttribute('aria-busy');
    }
}

function generateSolutionDesign(sessionId, btn) {
    return runGeneration(btn, 'Generating', () => fetch('/api/generate-solution-design/' + sessionId, {method: 'POST'}),
        'solution_design.docx');
}

function generateAllSolutionDesigns(company, btn) {
    return runGeneration(btn, 'Generating, about 30 s', () => fetch('/api/generate-all-solution-designs', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({company: company}),
    }), 'solution_design_all_systems.docx');
}
</script>
{% endblock %}'''

def render_page(template_str, **kwargs):
    """Render a child template that uses extends base and block tags."""
    content_match = re.search(r'\{% block content %\}(.*?)\{% endblock %\}', template_str, re.DOTALL)
    scripts_match = re.search(r'\{% block scripts %\}(.*?)\{% endblock %\}', template_str, re.DOTALL)

    content_block = content_match.group(1) if content_match else ''
    scripts_block = scripts_match.group(1) if scripts_match else ''

    kwargs.setdefault('stalled_days', STALLED_DAYS)
    kwargs.setdefault('threshold', CRITICALITY_THRESHOLD)
    full_template = BASE_TEMPLATE.replace('{% block content %}{% endblock %}', content_block)
    full_template = full_template.replace('{% block scripts %}{% endblock %}', scripts_block)

    return render_template_string(full_template, **kwargs)

@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        password = request.form.get('password', '')
        if password == ADMIN_PASSWORD:
            session['authenticated'] = True
            return redirect(url_for('dashboard'))
        else:
            error = 'Invalid password. Please try again.'
    return render_template_string(LOGIN_TEMPLATE, error=error)

@app.route('/logout')
def logout():
    session.pop('authenticated', None)
    return redirect(url_for('login'))

@app.route('/')
@login_required
def dashboard():
    return render_page(
        DASHBOARD_TEMPLATE,
        page_title='Overview',
        active_page='dashboard',
    )

@app.route('/questions')
@login_required
def questions_page():
    return render_page(
        QUESTIONS_TEMPLATE,
        page_title='Questions',
        active_page='questions',
    )

@app.route('/interviews')
@login_required
def interviews_page():
    return render_page(
        INTERVIEWS_TEMPLATE,
        page_title='Interviews',
        active_page='interviews',
        threshold=CRITICALITY_THRESHOLD,
    )

@app.route('/clients')
@login_required
def clients_page():
    return render_page(
        CLIENTS_TEMPLATE,
        page_title='Clients',
        active_page='clients',
        threshold=CRITICALITY_THRESHOLD,
    )

class ScoreError(ValueError):
    pass


def parse_score(value, *, integer=False):
    """Validate an admin-entered 0-100 score; None/'' clears it."""
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ScoreError('score must be a number between 0 and 100')
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ScoreError('score must be a number between 0 and 100')
    if not 0 <= number <= 100:
        raise ScoreError('score must be between 0 and 100')
    if integer:
        if number != int(number):
            raise ScoreError('score must be an integer')
        return int(number)
    return round(number, 2)


def score_json(value):
    return None if value is None else float(value)


def _iso(value):
    """Naive UTC datetimes from the database, as ISO with an explicit UTC offset."""
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _naive_utc(value):
    """ISO text (with or without offset) as a naive UTC datetime; None when unreadable."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def design_state(s):
    """When the Solution Design was last generated, and whether the interview changed since.

    The design copies the answers, the owner follow-ups and the open points of the review:
    a later owner answer or review makes the generated document out of date."""
    generated = s.design_generated_at
    if generated is None:
        return {'design_generated_at': None, 'design_outdated': False}
    review = s.answer_review if isinstance(s.answer_review, dict) else {}
    changes = [entry.get('updated_at') for entry in (s.owner_answers or {}).values() if isinstance(entry, dict)]
    changes.append(review.get('reviewed_at'))
    changed = [_naive_utc(c) for c in changes if c]
    return {'design_generated_at': _iso(generated), 'design_outdated': any(c and c > generated for c in changed)}


def mark_design_generated(session_ids):
    """Record the generation; the document is already built, so a failure here only logs."""
    session_ids = list(session_ids)
    try:
        with get_db() as db:
            now = datetime.utcnow()
            for s in db.query(OnboardingSession).filter(OnboardingSession.id.in_(session_ids)):
                s.design_generated_at = now
            db.commit()
    except Exception:
        logger.exception("Could not record the Solution Design generation for sessions %s", session_ids)


def session_scores(s):
    """Scores of an interview: manual criticality wins over the suggested one."""
    manual, suggested = score_json(s.criticality_score), score_json(s.suggested_criticality)
    review, pending = current_answer_review(s)
    return {
        'completeness_score': score_json(s.completeness_score),
        'criticality_score': manual,
        'suggested_criticality': suggested,
        'effective_criticality': effective_criticality(manual, suggested),
        'criticality_source': 'manual' if manual is not None else ('suggested' if suggested is not None else None),
        'reviewed': review is not None,
        'open_points': len(open_review_items(review.get('items'))) if review else None,
        'owner_answers_pending_review': len(pending),
        **design_state(s),
    }


def question_json(q):
    return {
        'id': q.id,
        'question': q.question,
        'system_type': q.system_type,
        'criticality_score': q.criticality_score,
    }


@app.route('/api/questions', methods=['GET'])
@login_required
def api_get_questions():
    with get_db() as db:
        questions = db.query(Question).order_by(Question.id.asc()).all()
        return jsonify([question_json(q) for q in questions])

@app.route('/api/questions', methods=['POST'])
@login_required
def api_create_question():
    data = request.get_json()
    if not data or not data.get('question'):
        return jsonify({'error': 'question is required'}), 400

    try:
        criticality = parse_score(data.get('criticality_score'), integer=True)
    except ScoreError as e:
        return jsonify({'error': str(e)}), 400

    with get_db() as db:
        question = Question(
            question=data['question'],
            system_type=data.get('system_type', 'Generic'),
            criticality_score=criticality,
        )
        db.add(question)
        db.commit()
        db.refresh(question)
        return jsonify(question_json(question)), 201

@app.route('/api/questions/<int:question_id>', methods=['GET'])
@login_required
def api_get_question(question_id):
    with get_db() as db:
        q = db.query(Question).filter(Question.id == question_id).first()
        if not q:
            return jsonify({'error': 'Question not found'}), 404
        return jsonify(question_json(q))

@app.route('/api/questions/<int:question_id>', methods=['PUT'])
@login_required
def api_update_question(question_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No data provided'}), 400

    with get_db() as db:
        q = db.query(Question).filter(Question.id == question_id).first()
        if not q:
            return jsonify({'error': 'Question not found'}), 404

        if 'question' in data:
            q.question = data['question']
        if 'system_type' in data:
            q.system_type = data['system_type']
        if 'criticality_score' in data:
            try:
                q.criticality_score = parse_score(data['criticality_score'], integer=True)
            except ScoreError as e:
                return jsonify({'error': str(e)}), 400

        db.commit()
        db.refresh(q)
        return jsonify(question_json(q))

@app.route('/api/questions/<int:question_id>', methods=['DELETE'])
@login_required
def api_delete_question(question_id):
    with get_db() as db:
        q = db.query(Question).filter(Question.id == question_id).first()
        if not q:
            return jsonify({'error': 'Question not found'}), 404
        db.delete(q)
        db.commit()
        return jsonify({'message': 'Question deleted'})

INTERVIEW_PHASES = {
    'language': 'Language selection',
    'company': 'Company input',
    'system': 'Target system input',
    'system_type': 'System type selection',
    'other_identification': 'System identification',
    'choose_method': 'Questionnaire method selection',
    'upload_excel': 'Awaiting Excel upload',
    'conversational_chat': 'Questionnaire in progress',
    'finalizing': 'Saving final results',
    'completed': 'Completed',
}


def checkpoint_interview(checkpoint, *, include_answers=False):
    """The column is the source of progress; the saved step is the source of phase."""
    try:
        state = json.loads(checkpoint.state_json)
        if not isinstance(state, dict):
            state = {}
    except (TypeError, ValueError):
        state = {}
    step = state.get('step') or 'unknown'
    result = {
        'started': interview_started(state),
        'thread_id': checkpoint.thread_id,
        'owner': checkpoint.owner,
        'company': state.get('company'),
        'target_system': state.get('system'),
        'system_type': state.get('system_type'),
        'step': step,
        'status_label': INTERVIEW_PHASES.get(step, step.replace('_', ' ').capitalize()),
        'progress': checkpoint.progress,
        'updated_at': _iso(checkpoint.updated_at),
        # Unknown activity (saved before the column existed) is not called stalled.
        'stalled': checkpoint.updated_at is not None
                   and datetime.utcnow() - checkpoint.updated_at > timedelta(days=STALLED_DAYS),
    }
    if include_answers:
        result['collected_data_original'] = state.get('answers') or {}
        result['questions'] = state.get('questions') or []
        result['document_partial'] = state.get('document_partial') or {}
        result['current_question'] = state.get('current_asked_question')
        result['other_infos'] = state.get('other_infos') or []
        result['document_names'] = state.get('document_names') or []
    return result


@app.route('/api/interviews/in-progress', methods=['GET'])
@login_required
def api_in_progress_interviews():
    with get_db() as db:
        checkpoints = db.query(OnboardingChatCheckpoint).order_by(
            OnboardingChatCheckpoint.owner, OnboardingChatCheckpoint.thread_id
        ).all()
        interviews = [checkpoint_interview(checkpoint) for checkpoint in checkpoints]
        # 100% answers can still be finalizing: completeness is not completion.
        items = [interview for interview in interviews if interview['started'] and interview['step'] != 'completed']
        filters = interview_filters()
        # Criticality and open points do not exist yet while an interview is in progress.
        filters.update(crit='', attention=False, todo='')
        items = [i for i in items if interview_matches(i, filters) and (not filters['stalled'] or i['stalled'])]
        if filters['sort'] in ('company', 'target'):
            items = sort_interviews(items, filters['sort'])
        else:  # latest activity first; unknown activity last
            items.sort(key=lambda i: i['updated_at'] or '', reverse=True)
        if request.args.get('page') is not None:
            page, size = interview_pagination()
            page = min(page, max(1, (len(items) + size - 1) // size))
            return jsonify(interview_page(items[(page-1)*size:page*size], len(items), page, size))
        return jsonify(items)


@app.route('/api/interviews/checkpoints/<thread_id>', methods=['GET'])
@login_required
def api_checkpoint_interview(thread_id):
    with get_db() as db:
        checkpoint = db.get(OnboardingChatCheckpoint, thread_id)
        if checkpoint is None:
            return jsonify({'error': 'Interview not found'}), 404
        return jsonify(checkpoint_interview(checkpoint, include_answers=True))


# Connector families used to cluster target systems on the overview.
CONNECTOR_CLUSTERS = [
    {'key': 'ad', 'label': 'Active Directory / Azure', 'tag': 'AD', 'system_types': ['AD-Azure']},
    {'key': 'sap', 'label': 'SAP', 'tag': 'SAP', 'system_types': ['SAP']},
    {'key': 'db', 'label': 'Database', 'tag': 'DB', 'system_types': ['Target DB']},
    {'key': 'ldap', 'label': 'LDAP', 'tag': 'LDAP', 'system_types': ['LDAP']},
    {'key': 'generic', 'label': 'Generic', 'tag': 'GEN', 'system_types': ['Generic']},
]
CRITICALITY_THRESHOLD = 70
# An interview in progress with no activity for this many days is "stalled".
STALLED_DAYS = int(os.getenv("STALLED_DAYS", "7"))


def connector_cluster(system_type):
    for cluster in CONNECTOR_CLUSTERS:
        if system_type in cluster['system_types']:
            return cluster['key']
    return 'generic'


def _average(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def priority_key(item):
    """Highest criticality first, unscored last; ties: least complete, then oldest."""
    criticality = item['criticality_score']
    completeness = item['completeness_score']
    return (
        criticality is None,
        -(criticality or 0),
        completeness if completeness is not None else 101,
        item['created_at'] or '',
        item['id'],
    )


@app.route('/api/target-systems/overview', methods=['GET'])
@login_required
def api_target_systems_overview():
    with get_db() as db:
        # The overview ranks by the criticality in force: confirmed, else suggested.
        systems = []
        for s in db.query(OnboardingSession).all():
            scores = session_scores(s)
            scores['criticality_score'] = scores.pop('effective_criticality')
            systems.append({
                'id': s.id,
                'company': s.company,
                'target_system': s.target_system,
                'system_type': s.system_type,
                'cluster': connector_cluster(s.system_type),
                'created_at': s.created_at.isoformat() if s.created_at else None,
                **scores,
            })
        checkpoints = db.query(OnboardingChatCheckpoint).all()
        in_progress = [c for c in map(checkpoint_interview, checkpoints)
                       if c['started'] and c['step'] != 'completed']

    clusters = []
    for cluster in CONNECTOR_CLUSTERS:
        members = [s for s in systems if s['cluster'] == cluster['key']]
        clusters.append({
            'key': cluster['key'],
            'label': cluster['label'],
            'tag': cluster['tag'],
            'systems': len(members),
            'companies': len({s['company'] for s in members if s['company']}),
            'in_progress': sum(1 for c in in_progress if connector_cluster(c['system_type']) == cluster['key']),
            'critical': sum(1 for s in members if (s['criticality_score'] or 0) >= CRITICALITY_THRESHOLD),
            'unscored': sum(1 for s in members if s['criticality_score'] is None),
            'avg_criticality': _average([s['criticality_score'] for s in members]),
            'avg_completeness': _average([s['completeness_score'] for s in members]),
            'max_criticality': max((s['criticality_score'] for s in members if s['criticality_score'] is not None), default=None),
        })
    # Clusters with the most urgent work first; empty clusters last.
    clusters.sort(key=lambda c: (c['systems'] == 0, -c['critical'], -(c['max_criticality'] or -1), -c['systems']))

    clients = client_overview(systems, in_progress)
    actions = {name: sum(1 for s in systems if pending(s)) for name, pending in INTERVIEW_ACTIONS.items()}
    return jsonify({
        'threshold': CRITICALITY_THRESHOLD,
        'totals': {
            'systems': len(systems),
            'critical': sum(c['critical'] for c in clusters),
            'unscored': sum(c['unscored'] for c in clusters),
            'in_progress': len(in_progress),
            'clients': len(clients),
            'clients_in_progress': sum(1 for c in clients if c['in_progress']),
            'clients_ready': sum(1 for c in clients if c['status'] == 'ready'),
            'clients_designed': sum(1 for c in clients if c['status'] == 'designed'),
            'systems_to_act_on': sum(1 for s in systems if interview_actions(s)),
            'stalled': sum(1 for c in in_progress if c['stalled']),
            'designs_outdated': sum(1 for s in systems if s['design_outdated']),
        },
        'actions': actions,
        'clients': clients,
        'clusters': clusters,
        'priority': sorted(systems, key=priority_key),
        'in_progress': sorted(
            ({k: c[k] for k in ('thread_id', 'company', 'target_system', 'system_type', 'progress', 'status_label',
                                'updated_at', 'stalled')} for c in in_progress),
            key=lambda c: c['updated_at'] or '', reverse=True),
    })


def client_overview(systems, in_progress):
    """One row per client, matched on the name without case or extra spaces.

    Status: 'review' while a completed system still needs an admin action,
    else 'in_progress' while an interview is still running, else 'designed' once an up-to-date
    Solution Design covers every system, else 'ready' for the Solution Design."""
    clients = {}

    def client(company):
        name = ' '.join((company or '').split())
        return clients.setdefault(_fold(name), {
            'company': name or None, 'systems': 0, 'in_progress': 0, 'connectors': set(), 'critical': 0,
            'max_criticality': None, 'open_points': 0, 'owner_answers_pending_review': 0, 'to_act_on': 0,
            'completeness': [], 'last_interview': None, 'stalled': 0, 'last_activity': None,
            'designed': 0, 'designs_outdated': 0, 'last_design': None,
        })

    for s in systems:
        c = client(s['company'])
        c['systems'] += 1
        c['connectors'].add(s['cluster'])
        crit = s['criticality_score']
        if crit is not None:
            c['max_criticality'] = crit if c['max_criticality'] is None else max(c['max_criticality'], crit)
            c['critical'] += crit >= CRITICALITY_THRESHOLD
        c['open_points'] += s['open_points'] or 0
        c['owner_answers_pending_review'] += s['owner_answers_pending_review'] or 0
        c['to_act_on'] += bool(interview_actions(s))
        c['completeness'].append(s['completeness_score'])
        if s['created_at'] and (c['last_interview'] is None or s['created_at'] > c['last_interview']):
            c['last_interview'] = s['created_at']
        if s['design_generated_at']:
            c['designed'] += 1
            c['designs_outdated'] += s['design_outdated']
            c['last_design'] = max(c['last_design'] or '', s['design_generated_at'])
    for item in in_progress:
        c = client(item['company'])
        c['in_progress'] += 1
        c['stalled'] += item['stalled']
        if item['updated_at']:
            c['last_activity'] = max(c['last_activity'] or '', item['updated_at'])
        if item['system_type']:
            c['connectors'].add(connector_cluster(item['system_type']))

    rows = []
    for c in clients.values():
        c['avg_completeness'] = _average(c.pop('completeness'))
        c['connectors'] = [k['key'] for k in CONNECTOR_CLUSTERS if k['key'] in c['connectors']]
        c['status'] = ('review' if c['to_act_on'] else 'in_progress' if c['in_progress'] or not c['systems']
                       else 'designed' if c['designed'] == c['systems'] and not c['designs_outdated'] else 'ready')
        rows.append(c)
    # Most urgent first: critical systems, then the highest criticality, then the most open work.
    rows.sort(key=lambda c: (-c['critical'], -(c['max_criticality'] if c['max_criticality'] is not None else -1),
                             -(c['to_act_on'] + c['open_points']), _fold(c['company']) or '\uffff'))
    return rows


CRITICALITY_BANDS = ('high', 'medium', 'low', 'unset')
INTERVIEW_SORTS = ('date', 'priority', 'company', 'target')
# Admin actions on a completed interview, in the order they are usually done.
INTERVIEW_ACTIONS = {
    'review': lambda s: not s.get('reviewed'),                                  # answers never reviewed
    'confirm': lambda s: s.get('criticality_source') == 'suggested',            # suggestion to confirm
    'owner': lambda s: bool(s.get('owner_answers_pending_review')),             # owner answer to review
    'clarify': lambda s: bool(s.get('open_points')),                            # points to clarify
}


def interview_actions(item):
    return [name for name, pending in INTERVIEW_ACTIONS.items() if pending(item)]


def criticality_band(score):
    if score is None:
        return 'unset'
    return 'high' if score >= CRITICALITY_THRESHOLD else 'medium' if score >= 40 else 'low'


def _fold(value):
    return ' '.join((value or '').split()).casefold()


def interview_filters():
    """Filters shared by both interview lists; an unknown value is a 400, not an empty list."""
    from flask import abort
    args = request.args
    filters = {
        'q': _fold(args.get('q')),
        'company': _fold(args.get('company')),
        'connector': args.get('connector') or '',
        'crit': args.get('crit') or '',
        'attention': args.get('attention') == '1',
        'todo': args.get('todo') or '',
        'stalled': args.get('stalled') == '1',
        'sort': args.get('sort') or 'date',
    }
    if filters['todo'] and filters['todo'] != 'any' and filters['todo'] not in INTERVIEW_ACTIONS:
        abort(400)
    if filters['connector'] and filters['connector'] not in {c['key'] for c in CONNECTOR_CLUSTERS}:
        abort(400)
    if filters['crit'] and filters['crit'] not in CRITICALITY_BANDS:
        abort(400)
    if filters['sort'] not in INTERVIEW_SORTS:
        abort(400)
    return filters


def interview_matches(item, filters):
    """Text, client and connector apply to every interview; criticality and open points
    exist only once an interview is completed, so they only narrow completed ones."""
    if filters['q'] and not any(filters['q'] in _fold(item.get(k)) for k in ('company', 'target_system')):
        return False
    if filters['company'] and _fold(item.get('company')) != filters['company']:
        return False
    if filters['connector'] and not (item.get('system_type') and connector_cluster(item['system_type']) == filters['connector']):
        return False
    if filters['crit'] and criticality_band(item.get('effective_criticality')) != filters['crit']:
        return False
    if filters['attention'] and not (item.get('open_points') or item.get('owner_answers_pending_review')):
        return False
    if filters['todo']:
        actions = interview_actions(item)
        if not (actions if filters['todo'] == 'any' else filters['todo'] in actions):
            return False
    return True


def sort_interviews(items, sort):
    if sort == 'priority':
        return sorted(items, key=lambda s: priority_key({**s, 'criticality_score': s['effective_criticality']}))
    if sort == 'company':
        return sorted(items, key=lambda s: (_fold(s['company']) or '￿', _fold(s['target_system'])))
    if sort == 'target':
        return sorted(items, key=lambda s: (_fold(s['target_system']) or '￿', _fold(s['company'])))
    return items  # 'date': the query already returns newest first


def interview_pagination():
    try:
        page = int(request.args.get('page', 1))
        size = int(request.args.get('page_size', 10))
    except ValueError:
        from flask import abort
        abort(400)
    if page < 1 or size not in (10, 25, 50, 100):
        from flask import abort
        abort(400)
    return page, size


def interview_page(items, total, page, size):
    return dict(items=items, total=total, page=page, page_size=size,
                pages=max(1, (total + size - 1) // size))


@app.route('/api/sessions', methods=['GET'])
@login_required
def api_get_sessions():
    filters = interview_filters()
    paged = request.args.get('page') is not None
    if paged:
        page, size = interview_pagination()
    with get_db() as db:
        sessions = db.query(OnboardingSession).order_by(OnboardingSession.created_at.desc(), OnboardingSession.id.desc()).all()
        result = []
        for s in sessions:
            item = {
                'id': s.id,
                'company': s.company,
                'target_system': s.target_system,
                'system_type': s.system_type,
                'created_at': s.created_at.isoformat() if s.created_at else None,
                **session_scores(s),
            }
            if not interview_matches(item, filters):
                continue
            # The paged list is a table: it never shows the answers, so it does not send them.
            if not paged:
                item['collected_data_original'] = answer_map(s.collected_data_original)
                item['collected_data_english'] = answer_map(s.collected_data_english)
            result.append(item)
    result = sort_interviews(result, filters['sort'])
    if not paged:
        return jsonify(result)
    total = len(result)
    page = min(page, max(1, (total + size - 1) // size))
    return jsonify(interview_page(result[(page - 1) * size:page * size], total, page, size))


@app.route('/api/interviews/facets', methods=['GET'])
@login_required
def api_interview_facets():
    """Clients and connectors to filter by, counted over completed and in-progress interviews."""
    with get_db() as db:
        companies = [c for (c,) in db.query(OnboardingSession.company).all()]
        for checkpoint in db.query(OnboardingChatCheckpoint).all():
            item = checkpoint_interview(checkpoint)
            if item['started'] and item['step'] != 'completed':
                companies.append(item['company'])
    names = {}
    for company in companies:
        if company and company.strip():
            names.setdefault(_fold(company), ' '.join(company.split()))
    return jsonify({
        'companies': sorted(names.values(), key=str.casefold),
        'connectors': [{'key': c['key'], 'label': c['label'], 'tag': c['tag'], 'system_types': c['system_types']}
                       for c in CONNECTOR_CLUSTERS],
        'criticality_threshold': CRITICALITY_THRESHOLD,
    })

@app.route('/api/sessions/<int:session_id>', methods=['GET'])
@login_required
def api_get_session(session_id):
    with get_db() as db:
        s = db.get(OnboardingSession, session_id)
        if not s:
            return jsonify({'error': 'Session not found'}), 404
        review, pending = current_answer_review(s)
        return jsonify({
            'id': s.id,
            'company': s.company,
            'target_system': s.target_system,
            'system_type': s.system_type,
            'created_at': s.created_at.isoformat() if s.created_at else None,
            **session_scores(s),
            'answer_review': review,
            'pending_owner_questions': sorted(pending),
            'owner': s.owner,
            'owner_answers': s.owner_answers or {},
            'questions': saved_questionnaire(db, s),
            'collected_data_original': answer_map(s.collected_data_original),
            'collected_data_english': review_source({}, answer_map(s.collected_data_english)),
        })


def answer_map(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def saved_questionnaire(db, s):
    checkpoint = db.get(OnboardingChatCheckpoint, s.thread_id) if s.thread_id else None
    if checkpoint is None:
        return []
    questions = checkpoint_interview(checkpoint, include_answers=True)['questions']
    if not isinstance(questions, list):
        return []
    return [q for q in questions if isinstance(q, str) and q.strip()]


def current_answer_review(s):
    review = s.answer_review if isinstance(s.answer_review, dict) else None
    reviewed_at = (review or {}).get('reviewed_at') or ''
    pending = {
        question for question, entry in (s.owner_answers or {}).items()
        if entry['updated_at'] > reviewed_at
    }
    if review and pending:
        review = {**review, 'items': [
            item for item in review.get('items', []) if item['question'].strip() not in pending
        ]}
    return review, pending


@app.route('/api/sessions/<int:session_id>/owner-answer', methods=['PUT'])
@login_required
def api_save_owner_answer(session_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Question and owner answer are required'}), 400
    question, answer = data.get('question'), data.get('answer')
    if not isinstance(question, str) or not question.strip():
        return jsonify({'error': 'Question is required'}), 400
    if not isinstance(answer, str) or not answer.strip() or len(answer.strip()) > 10000:
        return jsonify({'error': 'Enter an owner answer of 1 to 10,000 characters'}), 400
    question, answer = question.strip(), answer.strip()
    with get_db() as db:
        s = db.get(OnboardingSession, session_id, with_for_update=True)
        if not s:
            return jsonify({'error': 'Session not found'}), 404
        saved = s.owner_answers or {}
        review = s.answer_review if isinstance(s.answer_review, dict) else {}
        questions = {
            *saved_questionnaire(db, s), *answer_map(s.collected_data_original),
            *review_source({}, answer_map(s.collected_data_english)), *saved,
            *(item['question'] for item in review.get('items', [])),
        }
        if question not in {q.strip() for q in questions}:
            return jsonify({'error': 'Question does not belong to this interview'}), 400
        previous = saved.get(question, {})
        if previous.get('answer') == answer:
            return jsonify({'owner_answer': previous})
        if data.get('updated_at') != previous.get('updated_at'):
            return jsonify({'error': 'This answer changed. Refresh the interview before editing again'}), 409
        entry = {'answer': answer, 'updated_at': datetime.now(timezone.utc).isoformat(timespec='microseconds')}
        s.owner_answers = {**saved, question: entry}
        s.suggested_criticality = None
        db.commit()
        return jsonify({'owner_answer': entry})


@app.route('/api/sessions/<int:session_id>', methods=['PATCH'])
@login_required
def api_update_session_scores(session_id):
    """Admins assign the criticality of a completed interview."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or 'criticality_score' not in data:
        return jsonify({'error': 'criticality_score is required'}), 400
    try:
        criticality = parse_score(data['criticality_score'])
    except ScoreError as e:
        return jsonify({'error': str(e)}), 400
    with get_db() as db:
        s = db.get(OnboardingSession, session_id)
        if not s:
            return jsonify({'error': 'Session not found'}), 404
        s.criticality_score = criticality
        db.commit()
        return jsonify({'id': s.id, **session_scores(s)})


def _review_llm(system_prompt, user_message):
    return _call_llm(user_message, system_message=system_prompt, json_mode=True)


@app.route('/api/sessions/<int:session_id>/review', methods=['POST'])
@login_required
def api_review_session(session_id):
    """(Re)run the answer review of a completed interview and refresh the suggested criticality.

    The admin-confirmed criticality is left as it is.
    """
    with get_db() as db:
        s = db.get(OnboardingSession, session_id)
        if not s:
            return jsonify({'error': 'Session not found'}), 404
        owner_answers = s.owner_answers
        answers = _session_answers(s)
        present = {question.strip() for question in answers}
        previous_review = s.answer_review if isinstance(s.answer_review, dict) else {}
        questions = saved_questionnaire(db, s) + [
            item['question'] for item in previous_review.get('items', [])
        ]
        if not answers:
            return jsonify({'error': 'This interview has no answers to review'}), 400
        for question in questions:
            if question.strip() not in present:
                answers[question] = ''
                present.add(question.strip())
        try:
            review = review_payload(review_answers(answers, _review_llm))
        except ReviewError as e:
            logger.warning("Answer review failed for session %s: %s", session_id, e)
            return jsonify({'error': 'The answer review could not be completed: ' + str(e)}), 502
        s = db.get(OnboardingSession, session_id, with_for_update=True, populate_existing=True)
        if s is None:
            return jsonify({'error': 'Session not found'}), 404
        if s.owner_answers != owner_answers:
            return jsonify({'error': 'Owner answers changed during review. Run the review again'}), 409
        weights = {
            (q or '').strip(): w for q, w in db.query(Question.question, Question.criticality_score)
            .filter(Question.system_type == s.system_type)
        }
        s.answer_review = review
        s.suggested_criticality = calculate_suggested_criticality(review['items'], weights)
        db.commit()
        return jsonify({'id': s.id, **session_scores(s), 'answer_review': review})

SYSTEM_SCOPE_SECTIONS = """
DOCUMENT SCOPE: SINGLE TARGET SYSTEM CHAPTER

This text becomes one chapter of a document that covers several target systems of the same
company. The shared introduction (Purpose, References, Definitions, Project Objectives,
One Identity Manager overview and architecture, environment sizing) is written once elsewhere.
Output ONLY these sections, in this order, using these exact headings:

# Current State (As-Is)
# Current Issues
# Project Environments
# Integration with Authoritative Sources
# Integration with Target Systems
## Target System Summary
## Connector and Connection Configuration
## Account Definition and Identity Linking
## Attribute Mapping Logic
## Access Rights / Entitlements
## Synchronization and Provisioning
# RBAC Model
# Joiner, Mover and Leaver Processes
"""

STYLE_RULES = """
WRITING AND FORMATTING RULES

- Write in English, in a concise consultant style: short paragraphs, then lists or tables.
- Use a markdown table whenever you list items with the same properties
  (attributes and their rules, groups/roles and when they are assigned, environments, service accounts).
- Use `backticks` only for identifiers that must be typed exactly: OU paths, DNs, group, role,
  table, field and attribute names, account names, host names. Never for people, ordinary words,
  numbers or descriptive values.
- For a label with one value write a single line "- **Label:** value"; open a nested list only
  when the label has two or more values. Nest at most two levels (two-space indentation).
- Prefer a two-column table (Property | Value) for connector and configuration facts.
- Never number headings.
- Do not repeat the same fact in several sections: state it once where it belongs and refer to that section elsewhere.
- Do not write sentences about the interview itself ("the interview does not provide ...");
  simply mark the missing value as [TO BE DEFINED].
"""


def _build_llm_prompt(session_obj, scope="full"):
    """Build a strict, evidence-grounded LLM prompt from one interview session.

    scope="system" asks only for the target-system chapter used in the combined document.
    """
    interview_data = {
        str(k).strip(): str(v).strip()
        for k, v in _session_answers(session_obj).items()
        if str(k).strip() and str(v).strip()
    }

    company = session_obj.company or "[TO BE DEFINED]"
    target_system = session_obj.target_system or "[TO BE DEFINED]"
    system_type = session_obj.system_type or "[TO BE DEFINED]"

    qa_text = "\n".join(
        f"{idx}. Question: {question}\n   Answer: {answer}"
        for idx, (question, answer) in enumerate(interview_data.items(), start=1)
    ) or "[TO BE DEFINED]"

    template_filled = SOLUTION_DESIGN_TEMPLATE_PROMPT.format(
        company=company,
        target_system=target_system,
        system_type=system_type,
    )

    if system_type == "AD-Azure":
        system_mapping = """
SYSTEM-SPECIFIC MAPPING FOR AD-Azure:
Use interview answers about AD domains, OU hierarchy, employee/external OUs, disabled-account OUs, group OUs, group descriptions, standard/default groups, Office 365 license assignment, Azure AD Connect schedule, synchronization scope, network/firewall constraints, sample employee/external accounts, SAMAccountName and UPN conventions, account creation/modification/disabling, OU movement rules, exceptions, and custom scenarios.

Map them mainly to:
- Current State
- Project Environments
- Integration with Target Systems
- Connector and Connection Configuration
- Account Definition and Identity Linking
- Attribute Mapping Logic
- Access Rights / Entitlements
- Synchronization and Provisioning
- RBAC Model
- Joiner, Mover and Leaver Processes
"""
    elif system_type == "LDAP":
        system_mapping = """
SYSTEM-SPECIFIC MAPPING FOR LDAP:
Use interview answers about LDAP domains, DN hierarchy, employee/external DNs, disabled-account DNs, group DNs, group descriptions, standard/default groups, synchronization scope, network/firewall constraints, sample employee/external accounts, DN and names conventions, account creation/modification/disabling, DN movement rules, exceptions, and custom scenarios.

Map them mainly to:
- Current State
- Project Environments
- Integration with Target Systems
- Connector and Connection Configuration
- Account Definition and Identity Linking
- Attribute Mapping Logic
- Access Rights / Entitlements
- Synchronization and Provisioning
- RBAC Model
- Joiner, Mover and Leaver Processes
"""
    elif system_type == "Target DB":
        system_mapping = """
SYSTEM-SPECIFIC MAPPING FOR Target DB:
Use interview answers about deployment model, network location, authentication mechanism, authorization mechanism, database technology, country/business-unit instances, ongoing projects/upgrades, local user records, unique user key, multiple account/profile behavior, required AD groups for access, user profiling model, access-right tables, access-right attributes, user-friendly descriptions, assignment tables, employees/external users, departments with access, departments excluded from access, first-access process, account modification process, disabled/terminated user behavior, SoD rules, custom scenarios, connector service account, environments, mandatory/optional user attributes, user status attribute and values, and access-right naming convention.

Map them mainly to:
- Current State
- Project Environments
- Integration with Target Systems
- Connector and Connection Configuration
- Account Definition and Identity Linking
- Attribute Mapping Logic
- Access Rights / Entitlements
- Synchronization and Provisioning
- RBAC Model
- Joiner, Mover and Leaver Processes

Important Target DB rule:
If the interview mentions an Active Directory group required for basic access, that group must be explicitly included under Access Rights / Entitlements and, if relevant, under Synchronization and Provisioning.
"""
    elif system_type == "SAP":
        system_mapping = """
SYSTEM-SPECIFIC MAPPING FOR SAP:
Use interview answers about SAP version, SAP type, authentication, authorization, roles, profiles, modules, environments, connectors, technical users, provisioning, SoD, and custom scenarios.
If a detail is not available, use [TO BE DEFINED].
"""
    else:
        system_mapping = """
SYSTEM-SPECIFIC MAPPING FOR Generic:
Infer the integration approach only from explicit interview answers.
If connector type or integration mode cannot be inferred, use [TO BE DEFINED].
"""

    prompt = f"""
You are a Senior IAM / IGA Solution Architect and Senior Consultant.

Your task is to generate a professional Solution Design document based on one technical onboarding interview.

You must behave like a strict enterprise IAM consultant:
- Extract every relevant piece of information from the interview.
- Map each interview answer to the correct Solution Design section.
- Never omit information that is present in the interview.
- Never invent customer-specific information.
- Use [TO BE DEFINED] only when the information is not available in the interview.
- If information is partially available, write the available part and use [TO BE DEFINED] only for the missing sub-fields.
- Do not use [TO BE DEFINED] as a generic fallback if the interview provides usable information.
- Do not generate assumptions, fake details, fake server names, fake owners, fake schedules, fake workflows, fake architectures, fake authoritative sources, fake privileges, fake tables, fake fields, fake naming conventions, or fake processes.

SOURCE OF TRUTH

The only source of customer-specific truth is the interview data provided below.

You may use the Solution Design template only for:
- structure;
- standard section headings;
- generic One Identity Manager / IGA explanatory text;
- document style and professional tone.

You must not use the template to invent customer-specific facts.

SESSION METADATA

Company:
{company}

Target System:
{target_system}

System Type:
{system_type}

INTERVIEW DATA

Use the system owner's latest follow-up to supplement the initial answer.
When the follow-up explicitly corrects an initial detail, use the correction.

{qa_text}

SOLUTION DESIGN TEMPLATE / STRUCTURE TO FOLLOW

{template_filled}

SYSTEM-TYPE SPECIFIC MAPPING RULES

{system_mapping}
{STYLE_RULES}
{SYSTEM_SCOPE_SECTIONS if scope == "system" else ""}

MANDATORY ANALYSIS PROCESS

Before writing the final Solution Design, internally perform these steps:

1. Read all interview questions and answers carefully.
2. Extract all factual items from the interview.
   Examples of factual items:
   - system deployment model;
   - network location;
   - authentication mechanism;
   - authorization mechanism;
   - database technology;
   - environments;
   - instances;
   - tables;
   - fields;
   - keys;
   - usernames;
   - groups;
   - roles;
   - permissions;
   - service accounts;
   - privileges;
   - synchronization schedules;
   - lifecycle processes;
   - provisioning processes;
   - deactivation rules;
   - SoD constraints;
   - exceptions;
   - ongoing projects;
   - upgrade plans;
   - naming conventions;
   - owners;
   - approval workflows.

3. For every factual item, decide where it belongs in the Solution Design.
4. Ensure that every non-empty interview answer is represented somewhere in the final document.
5. If an answer is relevant to multiple sections, include it in all necessary sections without creating contradictions.
6. Only after this internal mapping, generate the Solution Design.

CRITICAL COMPLETENESS RULE

Every answer in the interview must be used.

If the interview contains a specific value such as:
- an AD group name;
- a database table;
- a database field;
- a service account;
- a role/profile name;
- a permission;
- an environment;
- a database version;
- a network zone;
- a synchronization frequency;
- a lifecycle rule;
- an exception;
- an upgrade or ongoing project;

then that value must appear explicitly in the final Solution Design.

Do not summarize away important technical details.

For example:
- If the interview mentions an AD group required for basic access, include it under Access Rights / Entitlements and, if relevant, under Synchronization and Provisioning.
- If the interview mentions a service account and its permissions, include both the account name and the exact permissions.
- If the interview mentions a table used for user records, role assignments, or access rights, include the exact table name.
- If the interview mentions a unique user key, include it under Account Definition and Identity Linking.
- If the interview mentions environments, include all of them under Project Environments.
- If the interview mentions an upgrade or parallel project, include it under Current State, Constraints, Risks, or Integration Considerations.

STRICT NON-HALLUCINATION RULE

You must not create any customer-specific detail that is not supported by the interview.

Incorrect behavior:
- Writing a synchronization schedule when none was provided.
- Inventing a server name, schema name, DB host, application owner, approval workflow, lifecycle timeline, or account definition name.
- Assuming that a process is automatic when the interview does not say so.
- Assuming an authoritative source if the interview does not mention one.
- Assuming SoD rules if the interview does not describe them.
- Assuming deactivation or deletion timing if not provided.

Correct behavior:
- Write the known details.
- For the missing part, write exactly: [TO BE DEFINED]

PARTIAL INFORMATION RULE

If a section asks for multiple details and the interview provides only some of them, do not mark the full section as [TO BE DEFINED].

Instead, write the available details and mark only the missing ones.

Example:

Connector and Connection Configuration:
- Connector type: Generic Database Connector
- Database technology: Oracle 19c Enterprise Edition
- Service account: SVC_IGA_CONNECTOR
- Expected privileges: SELECT, INSERT, UPDATE, DELETE on USERS and USER_ROLES
- Server name: [TO BE DEFINED]
- Schema name: [TO BE DEFINED]
- Synchronization schedule: [TO BE DEFINED]

OUTPUT REQUIREMENTS

Generate only the final Solution Design in markdown format.

Do not output:
- your internal analysis;
- the evidence mapping table;
- reasoning steps;
- comments about the prompt;
- code fences;
- JSON;
- explanations outside the document.

The document must be professional, structured, and suitable for an enterprise IAM / IGA Solution Design.

Use the same section order as the provided Solution Design template{" restricted to the DOCUMENT SCOPE above" if scope == "system" else ""}.

FINAL INTERNAL QUALITY CHECK BEFORE ANSWERING

Before producing the final answer, internally verify:

1. Every interview answer has been used at least once.
2. No customer-specific information has been invented.
3. Every missing field is marked exactly as [TO BE DEFINED].
4. Partial information has not been discarded.
5. Exact technical names from the interview are preserved.
6. No section contradicts the interview.
7. Generic IGA text is clearly separated from customer-specific facts.
8. All target-system-specific details are placed in the appropriate sections.

If any interview answer is not represented, revise the document before finalizing.
"""
    return prompt

def _call_llm(prompt, system_message=None, json_mode=False):
    """Call Azure OpenAI API and return the generated text (Solution Design by default)."""
    if not AZURE_API_KEY:
        raise Exception("Missing AZURE_API_KEY environment variable. Set it in .env file.")

    headers = {
        "Authorization": f"Bearer {AZURE_API_KEY}",
        "Content-Type": "application/json",
    }

    system_message = system_message or (
        "You are an expert IAM Solution Architect. "
        "Generate professional Solution Design documents in markdown. "
        "You must ground every populated detail in the provided interview data. "
        "Before using [TO BE DEFINED], verify that the interview does not provide that information. "
        "Never invent or assume customer-specific data."
    )

    payload = {
        "input": [
            {"role": "system", "content": system_message},
            {"role": "user", "content": prompt},
        ],
        "model": AZURE_LLM_MODEL,
    }
    if json_mode:
        payload["text"] = {"format": {"type": "json_object"}}

    logger.info("Calling Azure LLM (%s)", "json" if json_mode else "text")
    response = requests.post(
        AZURE_LLM_URL,
        headers=headers,
        json=payload,
        verify=False,
        timeout=180,
    )
    logger.info("Azure LLM response status: %s", response.status_code)
    response.raise_for_status()

    result = response.json()
    return result["output"][0]["content"][0]["text"]

DOCX_MIMETYPE = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
COMMON_SECTIONS_MARKDOWN = """# Purpose of the Document

{company} has started a project to install and integrate a new IGA solution that manages the life cycle of users, organizations and access rights, together with the related internal processes, provisioning and synchronization of the main target systems, the RBAC model and SoD rules.

This document describes the solution adopted, both in terms of functionality and architecture, and then the integration approach chosen for each target system covered by the onboarding interviews. It is intended for readers with technical knowledge in the IT and UAM areas of {company}.

# References

| Document title | Description |
|---|---|
| {company} - IGA - Installation Manual | Installation manual of the system. |
| {company} - IGA - Requirements Specifics | As-is context, functional and non-functional requirements, constraints and project deliverables. |

# Definitions, Abbreviations and Acronyms

| Term | Definition |
|---|---|
| AD | Active Directory |
| Entra ID | Microsoft cloud identity platform (formerly Azure AD) |
| DB | Database |
| IGA | Identity Governance and Administration |
| LDAP | Lightweight Directory Access Protocol |
| RBAC / ABAC | Role-Based / Attribute-Based Access Control |
| SoD | Segregation of Duties |
| UAM | User Access Management |

# Solution Description

## One Identity Manager Overview

One Identity Manager is the IGA platform used to manage identities, organizations and access rights across the connected target systems. The capabilities relevant to this project are:

- life cycle of identities and organizational units;
- access rights management, access requests and approval workflows;
- rules and roles (RBAC / ABAC) and SoD rules;
- target system management, provisioning and synchronization;
- recertification of access rights;
- auditing, reporting and monitoring.

## One Identity Manager Architecture

The standard architecture consists of the central repository (database), the web and application servers, one or more job servers that run provisioning and synchronization, the object layer that applies business logic, and the administrative clients. Sizing and placement of each component: [TO BE DEFINED].
"""


def _session_answers(session_obj):
    original = answer_map(session_obj.collected_data_original)
    english = review_source({}, answer_map(session_obj.collected_data_english))
    owner_answers = getattr(session_obj, 'owner_answers', None)
    if not owner_answers:
        return review_source(original, english)
    answers = dict(original)
    answers.update({q: value for q, value in english.items() if has_answer(value)})
    keys = {q.strip(): q for q in answers}
    for question, entry in owner_answers.items():
        key = keys.get(question, question)
        initial = answers.get(key)
        if isinstance(initial, dict) and 'answer' in initial:
            initial = initial['answer']
        follow_up = entry['answer']
        answers[key] = (
            f"Initial answer:\n{initial}\n\nSystem owner follow-up (latest):\n{follow_up}"
            if has_answer(initial) else follow_up
        )
    return answers


def _review_items(session_obj):
    review, pending = current_answer_review(session_obj)
    items = list((review or {}).get('items') or [])
    items.extend({'question': question, 'status': 'owner_answer_pending',
                  'reason': 'The owner follow-up is awaiting review.'} for question in sorted(pending))
    return items if review or pending else None


def _send_docx(doc, filename, reports=()):
    buffer = io.BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    response = send_file(buffer, as_attachment=True, download_name=filename, mimetype=DOCX_MIMETYPE)
    facts = sum(r['facts'] for r in reports)
    if reports:
        found = sum(r['found'] for r in reports)
        response.headers['X-Interview-Coverage'] = str(100.0 if not facts else round(found * 100 / facts, 1))
        response.headers['X-Interview-Facts'] = f'{found}/{facts}'
    return response


def _repair_llm(system_prompt, user_message):
    return _call_llm(user_message, system_message=system_prompt, json_mode=True)


def _design_markdown(prompt, answers):
    """Draft from the LLM, then add any interview fact the draft left out."""
    draft = _call_llm(prompt)
    before = design_coverage(answers, draft)
    content, report = complete_design(draft, answers, _repair_llm)
    logger.info("Solution design coverage: draft %s/%s, final %s/%s interview facts (%s%%)",
                before['found'], before['facts'], report['found'], report['facts'], report['percent'])
    if report['missing']:
        logger.warning("Facts still missing after repair: %s",
                       [f for r in report['missing'] for f in r['missing']])
    return content, report


def _safe_name(value, fallback):
    return re.sub(r'[^a-zA-Z0-9]+', '_', value or fallback).strip('_') or fallback


@app.route('/api/generate-solution-design/<int:session_id>', methods=['POST'])
@login_required
def api_generate_solution_design(session_id):
    try:
        with get_db() as db:
            s = db.query(OnboardingSession).filter(OnboardingSession.id == session_id).first()
            if not s:
                return jsonify({'error': 'Session not found'}), 404
            if not _session_answers(s):
                return jsonify({'error': 'This interview has no answers to design from'}), 400
            prompt = _build_llm_prompt(s)
            answers = _session_answers(s)
            company, target, kind = s.company, s.target_system, s.system_type
            generated_ids = [s.id]
            interview_date = s.created_at.strftime('%d/%m/%Y') if s.created_at else None
            review_items = _review_items(s)

        content, report = _design_markdown(prompt, answers)
        title = f'{company or "Company"} - IGA - Solution Design'
        doc = sd_docx.new_document(title, target or 'Target system', [
            ('Company', company), ('Target system', target), ('System type', kind),
            ('Source', f'Onboarding interview of {interview_date}' if interview_date else 'Onboarding interview'),
        ])
        sd_docx.add_markdown(doc, content)
        sd_docx.add_open_points(doc, review_items, heading_level=1)
        sd_docx.add_interview_record(doc, answers, 'Appendix: Onboarding Interview Record', heading_level=1)
        filename = f"{_safe_name(company, 'company')}_IGA_Solution_Design_{_safe_name(target, 'system')}.docx"
        response = _send_docx(doc, filename, [report])
        mark_design_generated(generated_ids)
        return response

    except requests.exceptions.RequestException as e:
        logger.warning("Solution design LLM error for session %s: %s", session_id, e)
        return jsonify({'error': f'LLM service error: {str(e)}'}), 502
    except Exception as e:
        logger.exception("Solution design generation failed for session %s", session_id)
        return jsonify({'error': str(e)}), 500


@app.route('/api/generate-all-solution-designs', methods=['POST'])
@login_required
def api_generate_all_solution_designs():
    try:
        data = request.get_json(silent=True)
        if not data or not data.get('company'):
            return jsonify({'error': 'company is required'}), 400
        company = data['company']

        with get_db() as db:
            sessions = db.query(OnboardingSession).filter(
                OnboardingSession.company == company
            ).order_by(OnboardingSession.system_type, OnboardingSession.target_system).all()
            if not sessions:
                return jsonify({'error': 'No sessions found for this company'}), 404
            systems = [{
                'id': s.id,
                'target': s.target_system, 'kind': s.system_type,
                'prompt': _build_llm_prompt(s, scope='system'),
                'answers': _session_answers(s),
                'review': _review_items(s),
            } for s in sessions if _session_answers(s)]
        if not systems:
            return jsonify({'error': 'No interview of this company has answers to design from'}), 400

        # One LLM call per target system, run side by side.
        with ThreadPoolExecutor(max_workers=min(4, len(systems))) as pool:
            results = list(pool.map(lambda item: _design_markdown(item['prompt'], item['answers']), systems))

        title = f'{company} - IGA - Solution Design'
        doc = sd_docx.new_document(title, 'All target systems', [
            ('Company', company),
            ('Target systems', '; '.join(f"{x['target'] or 'N/A'} ({x['kind'] or 'N/A'})" for x in systems)),
            ('Source', f'{len(systems)} onboarding interviews'),
        ])
        sd_docx.add_markdown(doc, COMMON_SECTIONS_MARKDOWN.format(company=company))
        doc.add_heading('Integration of the Target Systems', level=1)
        for item, (content, _) in zip(systems, results):
            doc.add_page_break()
            doc.add_heading(f"{item['target'] or 'N/A'} ({item['kind'] or 'N/A'})", level=1)
            sd_docx.add_markdown(doc, content, heading_offset=1)
            sd_docx.add_open_points(doc, item['review'], heading_level=2)
        doc.add_page_break()
        doc.add_heading('Appendix: Onboarding Interview Records', level=1)
        for item in systems:
            sd_docx.add_interview_record(doc, item['answers'], f"{item['target'] or 'N/A'} ({item['kind'] or 'N/A'})",
                                         heading_level=2, page_break=False)

        response = _send_docx(doc, f"{_safe_name(company, 'company')}_IGA_Solution_Design_All_Systems.docx",
                              [report for _, report in results])
        mark_design_generated(item['id'] for item in systems)
        return response

    except requests.exceptions.RequestException as e:
        logger.warning("Solution design LLM error for company %s: %s", data.get('company') if data else None, e)
        return jsonify({'error': f'LLM service error: {str(e)}'}), 502
    except Exception as e:
        logger.exception("Combined solution design generation failed")
        return jsonify({'error': str(e)}), 500

@app.errorhandler(404)
def not_found(e):
    return jsonify({'error': 'Not found'}), 404

@app.errorhandler(500)
def internal_error(e):
    return jsonify({'error': 'Internal server error'}), 500
