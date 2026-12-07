"""What the cloud engine's headline triage turned away (cloud_analyzer
CloudAnalyzer._triage), kept so the triage can be judged rather than trusted.

Every article it stops is recorded in data/triage_skips.json - time,
headline, source, link - the newest MAX_RECORDS only. A share of them
(config.CLOUD_TRIAGE_AUDIT_PCT) still gets the full analysis, and its
record carries what that said ('audit'): an audited article the full
analysis calls relevant at an alerting impact is a story the triage would
have lost. paper_report.py prints the summary (summary()).
"""

import json
import os
import threading

import config

FILE = 'data/triage_skips.json'
MAX_RECORDS = 500


class TriageLog:
    def __init__(self, filename=FILE, log=print):
        self.filename = filename
        self.log = log
        self.lock = threading.Lock()
        self.records = load(filename)

    def record(self, when, article, audit=None):
        """Add one turned-away article. `audit` is None, or what the full
        analysis said: {'relevant', 'impact', 'sentiment', 'ticker'}."""
        entry = {
            'at': when,
            'title': article.get('title'),
            'source': article.get('source'),
            'url': article.get('url'),
            'audit': audit,
        }
        with self.lock:
            self.records.append(entry)
            del self.records[:-MAX_RECORDS]
            self._save()

    def _save(self):
        tmp = self.filename + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.records, f, indent=1)
            os.replace(tmp, self.filename)
        except OSError as e:
            self.log(f"Error saving {self.filename}: {e}")


def load(filename=FILE):
    try:
        with open(filename, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def audit_from(data):
    """The audit record for a full analysis's reply `data` (a dict)."""
    data = data or {}
    return {
        'relevant': bool(data.get('is_relevant', False)),
        'impact': (data.get('impact') or None) if data.get('is_relevant') else None,
        'sentiment': (data.get('sentiment') or None) if data.get('is_relevant') else None,
        'ticker': data.get('ticker') if data.get('is_relevant') else None,
    }


def missed(audit):
    """Whether an audited article was one the triage should have passed:
    relevant, and at an impact that raises an alert."""
    return bool(audit and audit.get('relevant') and audit.get('impact')
                and config.impact_passes(str(audit['impact']).upper()))


def summary(records=None):
    """{'skipped', 'audited', 'relevant', 'missed', 'missed_titles'} over
    the records (the file's, by default)."""
    records = load() if records is None else records
    audited = [r for r in records if r.get('audit')]
    lost = [r for r in audited if missed(r['audit'])]
    return {
        'skipped': len(records),
        'audited': len(audited),
        'relevant': sum(1 for r in audited if r['audit'].get('relevant')),
        'missed': len(lost),
        'missed_titles': [r.get('title') for r in lost][-10:],
    }
