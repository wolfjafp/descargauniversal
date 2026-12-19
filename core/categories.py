"""
Safe folder navigator, breadcrumb builder, and subfolder creator.
Supports unlimited nesting depth (e.g. Videos Grabados -> Ciclo -> Curso -> Semana)
with Windows filename sanitization and strict path-traversal guards.
"""

import os
import re
from typing import Dict, Any, List, Tuple


_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}

_PROTECTED_APP_SUBDIRS = frozenset({
    "app", "core", "img", "motor", "vault", "python_runtime", "_temp", ".git", "docs",
})


def _is_unc_or_device_path(raw: str) -> bool:
    if not raw or "\x00" in raw:
        return True
    s = raw.strip()
    if s.startswith(("\\\\", "//")):
        return True
    drive = os.path.splitdrive(s)[0]
    return drive.startswith("\\\\")


class CategoryManager:
    """Manages destination folders, nested navigation, breadcrumbs, and safe subfolder creation."""

    def __init__(self, app_dir: str):
        self.app_dir = os.path.realpath(os.path.abspath(app_dir))
        self.default_root = os.path.join(self.app_dir, "Videos Grabados")
        self._protected_roots = [
            os.path.realpath(os.path.join(self.app_dir, sub))
            for sub in _PROTECTED_APP_SUBDIRS
        ]

    def is_protected_path(self, candidate: str) -> bool:
        """Block writing into app internals (`app/`, `core/`, `motor/`, `vault/`, etc.) or `app_dir` root."""
        real_cand = os.path.realpath(os.path.abspath(candidate))
        if real_cand == self.app_dir:
            return True
        for prot in self._protected_roots:
            try:
                if os.path.commonpath([prot, real_cand]) == prot:
                    return True
            except ValueError:
                continue
        return False

    def resolve_path(self, dest: str) -> str:
        base_dir = (dest or "").strip()
        if not base_dir or _is_unc_or_device_path(base_dir):
            return self.default_root
        if not os.path.isabs(base_dir):
            candidate = os.path.abspath(os.path.join(self.app_dir, base_dir))
        else:
            candidate = os.path.normpath(base_dir)
        if _is_unc_or_device_path(candidate) or self.is_protected_path(candidate):
            return self.default_root
        return candidate

    @staticmethod
    def sanitize_category_name(name: str) -> str:
        if not name:
            return ""
        clean = re.sub(r"[\x00-\x1f]", "", name)
        clean = re.sub(r'[\\/*?:"<>|]', "_", clean).strip()
        clean = clean.strip(".")
        if not clean or clean in (".", ".."):
            return ""
        stem = clean.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED:
            clean = f"_{clean}"
        return clean[:100]

    def resolve_output_dir(self, dest: str, category: str = "") -> str:
        resolved = self.resolve_path(dest)
        clean_cat = self.sanitize_category_name(category)
        if not clean_cat:
            return resolved
        target = os.path.abspath(os.path.join(resolved, clean_cat))
        try:
            if os.path.commonpath([os.path.abspath(resolved), target]) != os.path.abspath(resolved):
                return resolved
        except ValueError:
            return resolved
        if self.is_protected_path(target):
            return self.default_root
        return target

    def _build_breadcrumbs(self, abs_path: str) -> List[Dict[str, str]]:
        """
        Build clean, human-readable breadcrumbs:
        - Inside `Videos Grabados`: starts at `Videos Grabados` (hides noisy user/Desktop prefix).
        - Anywhere else: shows up to the last 4 folder levels cleanly.
        """
        norm_target = os.path.abspath(abs_path)
        norm_default = os.path.abspath(self.default_root)

        try:
            in_default = os.path.commonpath([norm_default, norm_target]) == norm_default
        except ValueError:
            in_default = False

        if in_default:
            crumbs = [{"name": os.path.basename(norm_default), "path": norm_default}]
            rel = os.path.relpath(norm_target, norm_default)
            if rel and rel != ".":
                acc = norm_default
                for part in rel.split(os.sep):
                    acc = os.path.join(acc, part)
                    crumbs.append({"name": part, "path": acc})
            return crumbs

        # External folder (e.g. D:\Cursos\2026 or C:\Users\...\Desktop\Clases)
        chain: List[Dict[str, str]] = []
        cur = norm_target
        while cur:
            name = os.path.basename(cur) or cur.rstrip("\\/")
            chain.append({"name": name, "path": cur})
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        chain.reverse()
        return chain[-4:] if len(chain) > 4 else chain

    def inspect_folder(self, dest: str) -> Dict[str, Any]:
        resolved = os.path.abspath(self.resolve_path(dest))
        # True portability fallback: if a saved path from another PC/USB no longer exists,
        # automatically fall back to this copy's own local `Videos Grabados` folder.
        if not os.path.isdir(resolved):
            resolved = os.path.abspath(self.default_root)
            os.makedirs(resolved, exist_ok=True)
        elif resolved == os.path.abspath(self.default_root):
            os.makedirs(resolved, exist_ok=True)

        subfolders: List[Dict[str, str]] = []
        if os.path.isdir(resolved):
            try:
                for item in sorted(os.listdir(resolved), key=str.lower):
                    if item.startswith("."):
                        continue
                    full_p = os.path.join(resolved, item)
                    if os.path.isdir(full_p):
                        subfolders.append({"name": item, "path": full_p})
            except Exception:
                pass

        parent = os.path.dirname(resolved)
        if parent == resolved:
            parent = ""

        return {
            "path": resolved,
            "name": os.path.basename(resolved) or resolved,
            "parent": parent,
            "default_root": os.path.abspath(self.default_root),
            "exists": os.path.isdir(resolved),
            "breadcrumbs": self._build_breadcrumbs(resolved),
            "subfolders": subfolders,
            # Backwards-compatible keys
            "categories": [s["name"] for s in subfolders],
            "resolved_path": resolved,
        }

    def create_category(self, dest: str, name: str) -> Tuple[bool, str, str]:
        resolved = os.path.abspath(self.resolve_path(dest))
        clean_name = self.sanitize_category_name(name)
        if not clean_name:
            return False, "Escribe un nombre de carpeta válido.", ""

        target_path = os.path.abspath(os.path.join(resolved, clean_name))
        try:
            if os.path.commonpath([resolved, target_path]) != resolved:
                return False, "Ruta de carpeta no permitida.", ""
        except ValueError:
            return False, "Ruta de carpeta no permitida.", ""
        if self.is_protected_path(target_path):
            return False, "No se pueden crear carpetas dentro de directorios internos del programa.", ""

        try:
            os.makedirs(target_path, exist_ok=True)
            return True, f"Carpeta '{clean_name}' lista.", clean_name
        except Exception as e:
            return False, f"No se pudo crear la carpeta: {e}", ""
