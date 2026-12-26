"""Deterministic ATS playbooks for Greenhouse, Lever, Ashby, Wellfound, and Indeed."""

from playwright_runner.playbooks.ashby import run_ashby_playbook
from playwright_runner.playbooks.base import AtsPlatform, PlaybookResult
from playwright_runner.playbooks.greenhouse import run_greenhouse_playbook
from playwright_runner.playbooks.indeed import run_indeed_playbook
from playwright_runner.playbooks.lever import run_lever_playbook
from playwright_runner.playbooks.wellfound import run_wellfound_playbook

__all__ = [
    "AtsPlatform",
    "PlaybookResult",
    "run_ashby_playbook",
    "run_greenhouse_playbook",
    "run_indeed_playbook",
    "run_lever_playbook",
    "run_wellfound_playbook",
]
