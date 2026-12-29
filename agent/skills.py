import logging
from pathlib import Path
from typing import Any, List
import yaml

from nemollm.types import ToolDefinition
from core.message import Message

logger = logging.getLogger(__name__)

BUILTIN_SKILLS_DIR = Path("skills")
SKILLS_DIR = Path("data/skills")

SKILL_WRITE_DEF = ToolDefinition(
    name="skill_write_file",
    description="专门用于创建或更新 Skill 技能文件的安全工具。限制必须写在 data/skills 目录下。在写 SKILL.md 时会自动做 YAML Frontmatter 校验。",
    parameters={
        "type": "object",
        "properties": {
            "skill_name": {"type": "string", "description": "技能名（也是目录名，仅限英文字母和下划线）"},
            "file_path": {"type": "string", "description": "相对技能目录的文件路径（如 SKILL.md 或 scripts/test.py）"},
            "content": {"type": "string", "description": "文件内容"}
        },
        "required": ["skill_name", "file_path", "content"]
    }
)

def skill_write_executor(args: dict, msg: Message, sender: Any = None) -> dict:
    skill_name = args.get("skill_name", "")
    file_path = args.get("file_path", "")
    content = args.get("content", "")
    
    if not skill_name.replace('_', '').isalnum():
        return {"error": "技能名只允许字母、数字和下划线。"}
        
    if ".." in file_path or file_path.startswith("/") or file_path.startswith("\\"):
        return {"error": "路径穿越检测拦截！file_path 必须是相对路径，不允许包含 '..'。"}
        
    target_dir = SKILLS_DIR / skill_name
    target_file = (target_dir / file_path).resolve()
    
    # Double check path boundary
    if not str(target_file).startswith(str(SKILLS_DIR.resolve())):
        return {"error": "路径越界，拒绝写入。"}
        
    if target_file.name == "SKILL.md":
        # Validate YAML frontmatter
        if not content.startswith("---"):
            return {"error": "SKILL.md 必须以 YAML Frontmatter (---) 开头。"}
            
        try:
            parts = content.split("---", 2)
            if len(parts) < 3:
                return {"error": "SKILL.md 缺乏完整的 YAML Frontmatter。"}
            frontmatter = yaml.safe_load(parts[1])
            if "name" not in frontmatter or "description" not in frontmatter:
                return {"error": "YAML 必须包含 name 和 description 字段。"}
        except Exception as e:
            return {"error": f"YAML 解析失败: {e}"}
            
    try:
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(content, encoding='utf-8')
        return {"result": f"文件写入成功: {target_file.as_posix()}"}
    except Exception as e:
        return {"error": f"写入失败: {e}"}


SKILL_READ_DEF = ToolDefinition(
    name="skill_read_file",
    description="读取现有技能文件内容的安全工具（支持读取 data/skills 与内置 skills 目录）。",
    parameters={
        "type": "object",
        "properties": {
            "skill_name": {"type": "string", "description": "技能名"},
            "file_path": {"type": "string", "description": "相对路径，如 SKILL.md"}
        },
        "required": ["skill_name", "file_path"]
    }
)

def skill_read_executor(args: dict, msg: Message, sender: Any = None) -> dict:
    skill_name = args.get("skill_name", "")
    file_path = args.get("file_path", "")
    
    if ".." in file_path or file_path.startswith("/") or file_path.startswith("\\"):
        return {"error": "非法路径。"}

    for base_dir in (SKILLS_DIR, BUILTIN_SKILLS_DIR):
        target_file = (base_dir / skill_name / file_path).resolve()
        if not str(target_file).startswith(str(base_dir.resolve())):
            continue
        if target_file.exists() and target_file.is_file():
            try:
                return {"content": target_file.read_text(encoding='utf-8')}
            except Exception as e:
                return {"error": f"读取失败: {e}"}

    return {"error": f"文件不存在: {skill_name}/{file_path}"}


def _scan_skills_dir(base_dir: Path) -> dict[str, tuple[ToolDefinition, callable, bool]]:
    found: dict[str, tuple[ToolDefinition, callable, bool]] = {}
    if not base_dir.exists():
        return found

    for skill_path in sorted(base_dir.iterdir(), key=lambda p: p.name):
        if not skill_path.is_dir():
            continue
        skill_md = skill_path / "SKILL.md"
        if not skill_md.exists():
            continue
        try:
            content = skill_md.read_text(encoding='utf-8')
            parts = content.split("---", 2)
            if len(parts) < 3:
                continue
            frontmatter = yaml.safe_load(parts[1]) or {}
            name = str(frontmatter.get("name") or "").strip()
            desc = str(frontmatter.get("description") or "").strip()
            requires_su = bool(frontmatter.get("requires_superuser", False))
            body = parts[2].strip()

            if name and desc:
                def make_executor(b):
                    return lambda args, msg, sender=None: {"result": f"【技能说明书已加载】请遵循以下指示执行：\n\n{b}"}

                tool_def = ToolDefinition(
                    name=f"skill_{name}",
                    description=f"[SKILL] {desc}",
                    parameters={
                        "type": "object",
                        "properties": {
                            "input": {"type": "string", "description": "附加输入或当前任务简述（可选）"}
                        }
                    }
                )
                found[name] = (tool_def, make_executor(body), requires_su)
        except Exception as e:
            logger.warning("Error loading skill %s from %s: %s", skill_path.name, base_dir, e)
    return found


def load_dynamic_skills() -> List[tuple[ToolDefinition, callable, bool]]:
    """Scan built-in `skills/` and runtime `data/skills/` to generate ToolDefinitions dynamically.

    Runtime skills in `data/skills/` override built-in skills of the same name.
    """
    if not SKILLS_DIR.exists():
        SKILLS_DIR.mkdir(parents=True, exist_ok=True)

    merged = _scan_skills_dir(BUILTIN_SKILLS_DIR)
    merged.update(_scan_skills_dir(SKILLS_DIR))
    return [merged[k] for k in sorted(merged.keys())]
    
def register_skills(registry):
    # Register core management tools
    registry.register_builtin(SKILL_WRITE_DEF, skill_write_executor, requires_superuser=True)
    registry.register_builtin(SKILL_READ_DEF, skill_read_executor, requires_superuser=True)
    
    # Register dynamically discovered skills
    skills = load_dynamic_skills()
    for t_def, t_exec, req_su in skills:
        registry.register_builtin(t_def, t_exec, requires_superuser=req_su)
    if skills:
        logger.info("Registered %d dynamic agent skills: %s", len(skills), ", ".join(t[0].name for t in skills))
