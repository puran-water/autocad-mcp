"""Command-line prompt sequences in mcp_dispatch.lsp (ported from PR #16).

AutoLISP cannot run offline, so these check the command text each handler sends.
"""

from pathlib import Path

LISP = (Path(__file__).resolve().parents[1] / "lisp-code" / "mcp_dispatch.lsp").read_text(encoding="utf-8")


def _defun(name):
    start = LISP.index(f"(defun {name} ")
    end = LISP.index("\n(defun ", start + 1)
    return LISP[start:end]


def _branch(cmd_name):
    start = LISP.index(f'((= cmd-name "{cmd_name}")')
    return LISP[start:LISP.index("\n    ((= cmd-name ", start + 1)]


def test_ellipse_answers_the_other_axis_prompt_with_a_distance():
    body = _defun("mcp-cmd-create-ellipse")
    assert "(* ratio (distance (list cx cy) (list mx my)))" in body
    assert "(list mx my 0.0) ratio)" not in body


def test_array_uses_classic_array_and_asks_only_needed_distances():
    body = _defun("mcp-cmd-entity-array")
    assert '"_.-ARRAY" ent "" "_R" rows cols)' in body
    assert "(if (> rows 1) (command row-dist))" in body
    assert "(if (> cols 1) (command col-dist))" in body
    assert '"_.ARRAY"' not in body


def test_save_as_dxf_answers_precision_then_name_and_escapes_path():
    body = _branch("drawing-save-as-dxf")
    assert '(command "_.SAVEAS" "_DXF" "" path "_Y")' in body
    assert '(command "_.SAVEAS" "_DXF" "" path))' in body
    assert "(mcp-escape-string path)" in body


def test_execute_lisp_secureload_setvar_cannot_abort():
    body = _defun("mcp-cmd-execute-lisp")
    assert "(vl-catch-all-apply 'setvar (list \"SECURELOAD\" 0))" in body
    assert '(setvar "SECURELOAD"' not in body


def test_block_inserts_preset_scale_and_rotation_without_attribute_prompts():
    helper = _defun("mcp-insert-block")
    assert '(setvar "ATTREQ" 0)' in helper
    assert '(command "_.-INSERT" name "_S" scale "_R" rotation (list x y 0.0))' in helper
    for name in ("mcp-cmd-block-insert-with-attribs", "mcp-cmd-block-insert"):
        body = _defun(name)
        assert "(mcp-insert-block name x y scale rotation)" in body
        assert '"_.INSERT"' not in body


def test_insert_with_attributes_fills_the_attributes_object():
    body = _defun("mcp-cmd-block-insert-with-attribs")
    assert '(foreach pair (mcp-json-get-flat-object params "attributes")' in body
    assert "(set_attribute_value ent (car pair) (cdr pair))" in body
