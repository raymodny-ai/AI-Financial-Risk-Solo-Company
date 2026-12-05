"""Playbook Markdown skill loader with YAML frontmatter parsing and dynamic routing."""
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence


_DEFAULT_PLAYBOOKS_DIR = Path(__file__).resolve().parent / "playbooks"


@dataclass
class PlaybookSkill:
    """Parsed analytical SOP playbook loaded from Markdown."""

    skill_id: str
    name: str
    departments: List[str]
    asset_classes: List[str]
    trigger_alerts: List[str]
    max_chars: int
    body: str
    source_file: str = ""

    @property
    def rendered_snippet(self) -> str:
        clipped = self.body[: self.max_chars].strip()
        return f"【技能框架：{self.name} ({self.skill_id})】\n{clipped}"


def _parse_list_val(raw: str) -> List[str]:
    s = raw.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return [item.strip().strip("'\"") for item in s.split(",") if item.strip()]


def parse_playbook_markdown(raw_text: str, filename: str = "") -> PlaybookSkill:
    """Parse lightweight YAML frontmatter + Markdown body without external YAML dependencies."""
    text = raw_text.lstrip("\ufeff")
    meta: Dict[str, str] = {}
    body = text.strip()

    if text.startswith("---"):
        lines = text.splitlines()
        end_idx = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx is not None:
            for line in lines[1:end_idx]:
                if ":" not in line or line.strip().startswith("#"):
                    continue
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
            body = "\n".join(lines[end_idx + 1 :]).strip()

    skill_id = meta.get("skill_id") or Path(filename).stem or "unnamed_skill"
    name = meta.get("name") or skill_id
    departments = _parse_list_val(meta.get("departments", "[specialists]"))
    asset_classes = _parse_list_val(meta.get("asset_classes", "[]"))
    trigger_alerts = _parse_list_val(meta.get("trigger_alerts", "[]"))
    try:
        max_chars = max(200, int(meta.get("max_chars", "1200")))
    except ValueError:
        max_chars = 1200

    body_clipped = body[:max_chars].strip()
    return PlaybookSkill(
        skill_id=skill_id,
        name=name,
        departments=departments,
        asset_classes=asset_classes,
        trigger_alerts=trigger_alerts,
        max_chars=max_chars,
        body=body_clipped,
        source_file=filename,
    )


class SkillLoader:
    """Loads and caches Markdown Playbook skills with hot-reload and alert-based matching."""

    def __init__(self, playbooks_dir: Optional[Path] = None) -> None:
        self.playbooks_dir = Path(playbooks_dir) if playbooks_dir else _DEFAULT_PLAYBOOKS_DIR
        self._cache: List[PlaybookSkill] = []
        self.reload()

    def reload(self) -> int:
        loaded: List[PlaybookSkill] = []
        if self.playbooks_dir.exists():
            for md_file in sorted(self.playbooks_dir.glob("*.md")):
                raw = md_file.read_text(encoding="utf-8")
                loaded.append(parse_playbook_markdown(raw, filename=md_file.name))
        self._cache = loaded
        return len(self._cache)

    def list_playbooks(self) -> List[PlaybookSkill]:
        return list(self._cache)

    def match_playbooks(
        self,
        department: str,
        asset_class: str,
        active_rule_ids: Sequence[str] = (),
        max_count: int = 2,
    ) -> List[PlaybookSkill]:
        if max_count <= 0:
            return []
        rule_set = {r for r in active_rule_ids if r}
        scored = []
        for pb in self._cache:
            if department not in pb.departments:
                continue
            if pb.asset_classes and asset_class not in pb.asset_classes:
                continue
            alert_hits = len(rule_set & set(pb.trigger_alerts))
            asset_bonus = 2 if (pb.asset_classes and asset_class in pb.asset_classes) else 0
            score = alert_hits * 10 + asset_bonus
            scored.append((score, alert_hits, pb.skill_id, pb))

        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return [item[3] for item in scored[:max_count]]


SKILL_LOADER = SkillLoader()
