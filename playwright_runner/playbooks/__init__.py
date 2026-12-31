"""Deterministic ATS playbooks for Greenhouse, Lever, Ashby, Wellfound, Indeed, and niche boards."""

from playwright_runner.playbooks.ashby import run_ashby_playbook
from playwright_runner.playbooks.base import AtsPlatform, PlaybookResult
from playwright_runner.playbooks.generic_form import (
    extract_generic_form_schema,
    run_generic_form_playbook,
)
from playwright_runner.playbooks.greenhouse import run_greenhouse_playbook
from playwright_runner.playbooks.indeed import run_indeed_playbook
from playwright_runner.playbooks.jobberman import run_jobberman_playbook
from playwright_runner.playbooks.lever import run_lever_playbook
from playwright_runner.playbooks.myjobmag import run_myjobmag_playbook
from playwright_runner.playbooks.trulyremote import run_trulyremote_playbook
from playwright_runner.playbooks.trulyremotework import run_trulyremotework_playbook
from playwright_runner.playbooks.wellfound import run_wellfound_playbook
from playwright_runner.playbooks.workable import run_workable_playbook

__all__ = [
    "AtsPlatform",
    "PlaybookResult",
    "extract_generic_form_schema",
    "run_ashby_playbook",
    "run_generic_form_playbook",
    "run_greenhouse_playbook",
    "run_indeed_playbook",
    "run_jobberman_playbook",
    "run_lever_playbook",
    "run_myjobmag_playbook",
    "run_trulyremote_playbook",
    "run_trulyremotework_playbook",
    "run_wellfound_playbook",
    "run_workable_playbook",
]
