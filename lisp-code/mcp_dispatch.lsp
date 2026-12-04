;;; mcp_dispatch.lsp — File-based IPC dispatcher for AutoCAD MCP v3.2 / IPC v3
;;;
;;; Protocol:
;;;   1. Python publishes pcad-v3-{id}.ready.json and a pending intent.
;;;   2. Python invokes mcp-dispatch-v3 with that exact request ID.
;;;   3. Exclusively create the decision directory, then move READY -> CLAIMED.
;;;   4. Python reads the matching atomic result; all evidence is retained.
;;; Legacy c:mcp-dispatch remains for older clients in its separate namespace.
;;;
;;; SECURITY: No raw eval — dispatcher uses a command whitelist/map.
;;; Compatible with AutoCAD LT 2024+.

;; Load dependencies
(if (not report-error)
  (defun report-error (msg) (princ (strcat "\nERROR: " msg)))
)

;; IPC directory
(setq *mcp-ipc-dir* "C:/temp/")
(setq *mcp-version* "3.2")

;; -----------------------------------------------------------------------
;; JSON-like output helpers (minimal, no external library)
;; -----------------------------------------------------------------------

(defun mcp-write-result (filepath request-id ok-flag payload error-msg / fp tmp-path)
  "Write a result JSON file. Atomic: write to .tmp then rename."
  (setq tmp-path (strcat filepath ".tmp"))
  (setq fp (open tmp-path "w"))
  (if fp
    (progn
      (write-line "{" fp)
      (write-line (strcat "  \"request_id\": \"" request-id "\",") fp)
      (if ok-flag
        (progn
          (write-line "  \"ok\": true," fp)
          (write-line (strcat "  \"payload\": " payload) fp)
        )
        (progn
          (write-line "  \"ok\": false," fp)
          (write-line (strcat "  \"error\": \"" (mcp-escape-string error-msg) "\"") fp)
        )
      )
      (write-line "}" fp)
      (close fp)
      ;; Rename .tmp to final path (atomic on NTFS)
      (vl-file-rename tmp-path filepath)
    )
    (princ (strcat "\nMCP: Cannot open result file: " tmp-path))
  )
)

(defun mcp-int->hex4 (n / digits out)
  "Format an integer 0..65535 as 4 uppercase hex digits."
  (setq digits "0123456789ABCDEF" out "")
  (repeat 4
    (setq out (strcat (substr digits (1+ (rem n 16)) 1) out)
          n (/ n 16))
  )
  out
)

(defun mcp-escape-string (s / out)
  "Escape a string for JSON: quotes, backslashes, control chars and non-ASCII
   (as \\uXXXX), so the result file is plain ASCII and always valid JSON."
  (if (null s) (setq s ""))
  (foreach c (vl-string->list s)
    (setq out
      (cons
        (cond
          ((= c 34) "\\\"")
          ((= c 92) "\\\\")
          ((= c 10) "\\n")
          ((= c 13) "\\r")
          ((= c 9) "\\t")
          ((or (< c 32) (> c 126)) (strcat "\\u" (mcp-int->hex4 c)))
          (t (chr c))
        )
        out))
  )
  (if out (apply 'strcat (reverse out)) "")
)

(defun mcp-read-file-lines (filepath / fp line lines)
  "Read all lines from a file into a single string."
  (setq fp (open filepath "r"))
  (if (not fp) (progn (princ (strcat "\nMCP: Cannot read: " filepath)) nil)
    (progn
      (setq lines "")
      (while (setq line (read-line fp))
        (setq lines (strcat lines line))
      )
      (close fp)
      lines
    )
  )
)

;; -----------------------------------------------------------------------
;; Simple JSON parser (extracts string values by key)
;; -----------------------------------------------------------------------

(defun mcp-hex->int (s / n i)
  "Parse a hex string (e.g. \"00C7\") into an integer."
  (setq n 0 i 1)
  (while (<= i (strlen s))
    (setq n (+ (* n 16) (vl-string-search (strcase (substr s i 1)) "0123456789ABCDEF"))
          i (1+ i))
  )
  n
)

(defun mcp-json-parse-string-at (json pos / len out ch esc)
  "Decode a JSON string starting at 1-based POS (just after the opening quote).
   Handles \\\" \\\\ \\/ \\n \\r \\t \\b \\f and \\uXXXX escapes."
  (setq len (strlen json))
  (while (and (<= pos len) (/= (setq ch (substr json pos 1)) "\""))
    (if (= ch "\\")
      (progn
        (setq esc (substr json (1+ pos) 1))
        (cond
          ((= esc "n") (setq out (cons "\n" out) pos (+ pos 2)))
          ((= esc "r") (setq out (cons "\r" out) pos (+ pos 2)))
          ((= esc "t") (setq out (cons "\t" out) pos (+ pos 2)))
          ((= esc "b") (setq pos (+ pos 2)))
          ((= esc "f") (setq pos (+ pos 2)))
          ((= esc "u")
           (setq out (cons (chr (mcp-hex->int (substr json (+ pos 2) 4))) out)
                 pos (+ pos 6)))
          (t (setq out (cons esc out) pos (+ pos 2)))  ; \" \\ \/
        )
      )
      (setq out (cons ch out) pos (1+ pos))
    )
  )
  (if out (apply 'strcat (reverse out)) "")
)

(defun mcp-json-get-string (json key / search-str pos len ch start)
  "Extract the value for KEY as a string. String values are unescaped;
   numbers and booleans are returned as their literal text; null gives nil."
  (setq search-str (strcat "\"" key "\""))
  (setq pos (vl-string-search search-str json))
  (if (null pos) nil
    (progn
      (setq pos (vl-string-search ":" json (+ pos (strlen search-str))))
      (if (null pos) nil
        (progn
          (setq pos (+ pos 2) len (strlen json))  ; 1-based position after colon
          (while (and (<= pos len) (member (substr json pos 1) '(" " "\t" "\n" "\r")))
            (setq pos (1+ pos))
          )
          (setq ch (substr json pos 1))
          (cond
            ((= ch "\"") (mcp-json-parse-string-at json (1+ pos)))
            ((or (= ch "{") (= ch "[")) nil)
            (t
             (setq start pos)
             (while (and (<= pos len) (not (member (substr json pos 1) '("," "}" "]" " " "\t" "\n" "\r"))))
               (setq pos (1+ pos))
             )
             (setq ch (substr json start (- pos start)))
             (if (= ch "null") nil ch))
          )
        )
      )
    )
  )
)

(defun mcp-json-get-number (json key / search-str pos num-start num-end ch)
  "Extract a number value for a given key from JSON text."
  (setq search-str (strcat "\"" key "\""))
  (setq pos (vl-string-search search-str json))
  (if (null pos) nil
    (progn
      (setq pos (vl-string-search ":" json pos))
      (if (null pos) nil
        (progn
          (setq pos (+ pos 2))  ; 0-based search result + 2 = 1-based position after colon
          ;; Skip whitespace
          (while (and (<= pos (strlen json))
                      (member (substr json pos 1) '(" " "\t" "\n")))
            (setq pos (1+ pos))
          )
          ;; Read number
          (setq num-start pos num-end pos)
          (while (and (<= num-end (strlen json))
                      (or (member (substr json num-end 1) '("0" "1" "2" "3" "4" "5" "6" "7" "8" "9" "." "-" "+" "e" "E"))
                      ))
            (setq num-end (1+ num-end))
          )
          (if (> num-end num-start)
            (atof (substr json num-start (- num-end num-start)))
            ;; Value is not a bare number: accept numeric strings ("1.5"), else nil
            ((lambda (s) (if (and s (distof s)) (distof s) nil)) (mcp-json-get-string json key))
          )
        )
      )
    )
  )
)

;; -----------------------------------------------------------------------
;; String splitting utility (used by semicolon-delimited encodings)
;; -----------------------------------------------------------------------

(defun mcp-split-string (str delim / pos result token)
  "Split a string by single-char delimiter. Returns a list of strings."
  (setq result '())
  (while (setq pos (vl-string-search delim str))
    (setq token (substr str 1 pos))
    (setq result (append result (list token)))
    (setq str (substr str (+ pos 2)))
  )
  (setq result (append result (list str)))
  result
)

;; -----------------------------------------------------------------------
;; Geometry helpers for entity-get (LWPOLYLINE/POLYLINE/HATCH)
;; Bulged segments are circular arcs: arc length, and the circular segment
;; between chord and arc in the area. Length and area come from AutoCAD's
;; own curve/Area properties when they answer; otherwise they are computed
;; from the vertices and bulges (DXF 42), as the ezdxf backend does.
;; -----------------------------------------------------------------------

(defun mcp-assoc-all (key alist / result pair)
  "Return list of cdr values for every entry in alist whose car matches key,
   in original order. Needed because LWPOLYLINE stores one group-10 entry per
   vertex, and plain (assoc) only ever returns the first match."
  (setq result '())
  (foreach pair alist
    (if (= (car pair) key)
      (setq result (cons (cdr pair) result))
    )
  )
  (reverse result)
)

(defun mcp-safe-number (fn args / r)
  "Apply fn to args; the number it returns, or nil on any error."
  (setq r (vl-catch-all-apply fn args))
  (if (and (not (vl-catch-all-error-p r)) (numberp r)) r nil)
)

(defun mcp-native-length (ent / end-param)
  "Curve length from AutoCAD (vlax-curve), nil when unavailable."
  (vl-catch-all-apply 'vl-load-com nil)
  (setq end-param (mcp-safe-number 'vlax-curve-getEndParam (list ent)))
  (if end-param (mcp-safe-number 'vlax-curve-getDistAtParam (list ent end-param)) nil)
)

(defun mcp-native-area (ent / obj)
  "Area property from AutoCAD (net of islands for a HATCH), nil when unavailable."
  (vl-catch-all-apply 'vl-load-com nil)
  (setq obj (vl-catch-all-apply 'vlax-ename->vla-object (list ent)))
  (if (vl-catch-all-error-p obj) nil (mcp-safe-number 'vla-get-Area (list obj)))
)

(defun mcp-bulge-segment (p1 p2 b / chord theta radius seg)
  "(length signed-area-term) of the segment p1 -> p2 with bulge b."
  (setq chord (distance (list (car p1) (cadr p1) 0.0) (list (car p2) (cadr p2) 0.0)))
  (if (or (null b) (equal b 0.0 1e-12) (equal chord 0.0 1e-12))
    (list chord 0.0)
    (progn
      (setq theta (* 4.0 (atan (abs b))))
      (setq radius (/ chord (* 2.0 (sin (/ theta 2.0)))))
      (setq seg (* 0.5 radius radius (- theta (sin theta))))
      (list (* radius theta) (if (< b 0) (- seg) seg))
    )
  )
)

(defun mcp-polyline-geometry (pts bulges closed / n i stop p1 p2 seg len sum)
  "(length area) of a 2D polyline honouring bulges; area is nil when open.
   A closed polyline includes its closing segment (last vertex's bulge)."
  (setq n (length pts) len 0.0 sum 0.0 i 0)
  (setq stop (if closed n (1- n)))
  (while (< i stop)
    (setq p1 (nth i pts) p2 (nth (rem (1+ i) n) pts))
    (setq seg (mcp-bulge-segment p1 p2 (nth i bulges)))
    (setq len (+ len (car seg)))
    (setq sum (+ sum (* 0.5 (- (* (car p1) (cadr p2)) (* (car p2) (cadr p1)))) (cadr seg)))
    (setq i (1+ i))
  )
  (list len (if closed (abs sum) nil))
)

(defun mcp-polyline3d-length (pts closed / n i stop total)
  "Straight-segment length of a 3D polyline."
  (setq n (length pts) total 0.0 i 0)
  (setq stop (if closed n (1- n)))
  (while (< i stop)
    (setq total (+ total (distance (nth i pts) (nth (rem (1+ i) n) pts))))
    (setq i (1+ i))
  )
  total
)

(defun mcp-num-json (x)
  "A number as JSON, or null."
  (if x (rtos x 2 6) "null")
)

(defun mcp-points-to-json (pts / s first pt)
  "Format a list of (x y [z]) points as a JSON array of [x,y] pairs."
  (setq s "[" first T)
  (foreach pt pts
    (if (not first) (setq s (strcat s ",")))
    (setq first nil)
    (setq s (strcat s "[" (rtos (car pt) 2 6) "," (rtos (cadr pt) 2 6) "]"))
  )
  (strcat s "]")
)

(defun mcp-points3-to-json (pts / s first pt)
  "Format a list of (x y z) points as a JSON array of [x,y,z] triples."
  (setq s "[" first T)
  (foreach pt pts
    (if (not first) (setq s (strcat s ",")))
    (setq first nil)
    (setq s (strcat s "[" (rtos (car pt) 2 6) "," (rtos (cadr pt) 2 6) ","
                    (rtos (if (caddr pt) (caddr pt) 0.0) 2 6) "]"))
  )
  (strcat s "]")
)

(defun mcp-numbers-to-json (nums / s first x)
  "Format a list of numbers as a JSON array."
  (setq s "[" first T)
  (foreach x nums
    (if (not first) (setq s (strcat s ",")))
    (setq first nil)
    (setq s (strcat s (rtos x 2 6)))
  )
  (strcat s "]")
)

(defun mcp-polyline-json (ent pts bulges closed / geom len area)
  "JSON fields of a 2D polyline: points, bulges, closed, length, area (null if open)."
  (setq geom (mcp-polyline-geometry pts bulges closed))
  (setq len (mcp-native-length ent))
  (if (null len) (setq len (car geom)))
  (setq area (if closed (mcp-native-area ent) nil))
  (if (and closed (null area)) (setq area (cadr geom)))
  (strcat ",\"points\":" (mcp-points-to-json pts)
          ",\"bulges\":" (mcp-numbers-to-json bulges)
          ",\"closed\":" (if closed "true" "false")
          ",\"length\":" (rtos len 2 6)
          ",\"area\":" (mcp-num-json area))
)

(defun mcp-hatch-get-json (ent ent-data handle elayer
                           / prefix style-code style num-paths remaining k flag
                             has-bulge closed-flag nverts vcount vpts vbulges geom
                             loops loop-json all-poly poly-area area note)
  "HATCH payload: per-loop boundaries (polyline loops with points and bulges;
   edge loops by type only) and the net area. The area is AutoCAD's own Area
   property (islands subtracted by the hatch style). Without it, a single
   polyline loop is computed from its vertices and bulges; any other boundary
   returns area null with area_note, never a silent sum of loops."
  (setq prefix (strcat "{\"type\":\"HATCH\",\"handle\":\"" handle "\",\"layer\":\"" elayer "\""))
  (setq style-code (cdr (assoc 75 ent-data)))
  (setq style (cond ((= style-code 0) "normal") ((= style-code 1) "outer")
                    ((= style-code 2) "ignore") (t "unknown")))
  (setq num-paths (cdr (assoc 91 ent-data)))
  (if (null num-paths) (setq num-paths 0))
  (setq remaining (cdr (member (assoc 91 ent-data) ent-data)))
  (setq loops "" k 0 all-poly T poly-area nil)
  (while (< k num-paths)
    (while (and remaining (/= (caar remaining) 92))
      (setq remaining (cdr remaining))
    )
    (if remaining
      (progn
        (setq flag (cdar remaining) remaining (cdr remaining))
        (setq loop-json (strcat "{\"external\":" (if (= 1 (logand flag 1)) "true" "false")
                                ",\"outermost\":" (if (= 16 (logand flag 16)) "true" "false")))
        (if (= 2 (logand flag 2))
          (progn
            (setq has-bulge (cdr (assoc 72 remaining)))
            (setq closed-flag (cdr (assoc 73 remaining)))
            (setq nverts (cdr (assoc 93 remaining)))
            (setq vpts '() vbulges '() vcount 0)
            (while (and remaining (< vcount nverts))
              (while (and remaining (/= (caar remaining) 10))
                (setq remaining (cdr remaining))
              )
              (if remaining
                (progn
                  (setq vpts (cons (cdar remaining) vpts) remaining (cdr remaining))
                  (if (and remaining (= (caar remaining) 42))
                    (setq vbulges (cons (cdar remaining) vbulges) remaining (cdr remaining))
                    (setq vbulges (cons 0.0 vbulges))
                  )
                )
              )
              (setq vcount (1+ vcount))
            )
            (setq vpts (reverse vpts) vbulges (reverse vbulges))
            (setq geom (mcp-polyline-geometry vpts vbulges T))
            (setq poly-area (cadr geom))
            (setq loop-json (strcat loop-json ",\"path_type\":\"polyline\""
                                    ",\"points\":" (mcp-points-to-json vpts)
                                    ",\"bulges\":" (mcp-numbers-to-json vbulges)
                                    ",\"closed\":" (if (= closed-flag 1) "true" "false")
                                    ",\"area\":" (rtos poly-area 2 6) "}"))
          )
          (progn
            (setq all-poly nil)
            (setq loop-json (strcat loop-json ",\"path_type\":\"edge\"}"))
          )
        )
        (setq loops (strcat loops (if (= k 0) "" ",") loop-json))
      )
      (setq all-poly nil)
    )
    (setq k (1+ k))
  )
  (setq area (mcp-native-area ent) note nil)
  (if (null area)
    (if (and all-poly (= num-paths 1))
      (setq area poly-area)
      (setq note "AutoCAD returned no Area and the boundary has islands or edge loops; not computed")
    )
  )
  (strcat prefix ",\"hatch_style\":\"" style "\""
          ",\"boundaries\":[" loops "]"
          ",\"area\":" (mcp-num-json area)
          ",\"area_approximate\":false"
          (if note (strcat ",\"area_note\":\"" note "\"") "")
          "}")
)

;; -----------------------------------------------------------------------
;; Command dispatcher — WHITELIST ONLY, no eval
;; -----------------------------------------------------------------------

(defun mcp-dispatch-command (cmd-name params-json / result)
  "Dispatch a command by name. Returns (ok . payload-or-error)."
  (cond
    ;; --- Ping ---
    ((= cmd-name "ping")
     (cons T (strcat "{\"pong\":true,\"version\":\"" *mcp-version* "\",\"drawing\":\""
                     (mcp-escape-string (getvar "DWGNAME")) "\"}")))

    ;; --- Freehand LISP execution ---
    ((= cmd-name "execute-lisp")
     (mcp-cmd-execute-lisp params-json))

    ;; --- Undo / Redo ---
    ((= cmd-name "undo")
     (command "_.UNDO" "1") (cons T "\"undone\""))

    ((= cmd-name "redo")
     (command "_.REDO") (cons T "\"redone\""))

    ;; --- Drawing info ---
    ((= cmd-name "drawing-info")
     (mcp-cmd-drawing-info))

    ;; --- Layer operations ---
    ((= cmd-name "layer-list")
     (mcp-cmd-layer-list))

    ((= cmd-name "layer-create")
     (mcp-cmd-layer-create params-json))

    ((= cmd-name "layer-set-current")
     (mcp-cmd-layer-set-current params-json))

    ((= cmd-name "layer-set-properties")
     (mcp-cmd-layer-set-properties params-json))

    ((= cmd-name "layer-freeze")
     (mcp-cmd-layer-freeze params-json))

    ((= cmd-name "layer-thaw")
     (mcp-cmd-layer-thaw params-json))

    ((= cmd-name "layer-lock")
     (mcp-cmd-layer-lock params-json))

    ((= cmd-name "layer-unlock")
     (mcp-cmd-layer-unlock params-json))

    ;; --- Entity creation ---
    ((= cmd-name "create-line")
     (mcp-cmd-create-line params-json))

    ((= cmd-name "create-circle")
     (mcp-cmd-create-circle params-json))

    ((= cmd-name "create-polyline")
     (mcp-cmd-create-polyline params-json))

    ((= cmd-name "create-rectangle")
     (mcp-cmd-create-rectangle params-json))

    ((= cmd-name "create-text")
     (mcp-cmd-create-text params-json))

    ((= cmd-name "create-arc")
     (mcp-cmd-create-arc params-json))

    ((= cmd-name "create-ellipse")
     (mcp-cmd-create-ellipse params-json))

    ((= cmd-name "create-mtext")
     (mcp-cmd-create-mtext params-json))

    ((= cmd-name "create-hatch")
     (mcp-cmd-create-hatch params-json))

    ;; --- Entity queries ---
    ((= cmd-name "entity-count")
     (mcp-cmd-entity-count params-json))

    ((= cmd-name "entity-list")
     (mcp-cmd-entity-list params-json))

    ((= cmd-name "entity-get")
     (mcp-cmd-entity-get params-json))

    ((= cmd-name "entity-erase")
     (mcp-cmd-entity-erase params-json))

    ;; --- Entity modification ---
    ((= cmd-name "entity-move")
     (mcp-cmd-entity-move params-json))

    ((= cmd-name "entity-copy")
     (mcp-cmd-entity-copy params-json))

    ((= cmd-name "entity-rotate")
     (mcp-cmd-entity-rotate params-json))

    ((= cmd-name "entity-scale")
     (mcp-cmd-entity-scale params-json))

    ((= cmd-name "entity-mirror")
     (mcp-cmd-entity-mirror params-json))

    ((= cmd-name "entity-offset")
     (mcp-cmd-entity-offset params-json))

    ((= cmd-name "entity-array")
     (mcp-cmd-entity-array params-json))

    ((= cmd-name "entity-fillet")
     (mcp-cmd-entity-fillet params-json))

    ((= cmd-name "entity-chamfer")
     (mcp-cmd-entity-chamfer params-json))

    ;; --- View ---
    ((= cmd-name "zoom-extents")
     (command "_.ZOOM" "_E")
     (cons T "\"zoomed to extents\""))

    ((= cmd-name "zoom-window")
     (progn
       (setq x1 (mcp-json-get-number params-json "x1"))
       (setq y1 (mcp-json-get-number params-json "y1"))
       (setq x2 (mcp-json-get-number params-json "x2"))
       (setq y2 (mcp-json-get-number params-json "y2"))
       (command "_.ZOOM" "_W" (list x1 y1 0) (list x2 y2 0))
       (cons T "\"zoomed to window\"")))

    ;; --- Drawing file ops ---
    ((= cmd-name "drawing-save")
     (progn
       (setq path (mcp-json-get-string params-json "path"))
       (if (and path (> (strlen path) 0))
         (progn
           (setvar "FILEDIA" 0)
           (command "_.SAVEAS" "" path)
           (setvar "FILEDIA" 1)
           (cons T (strcat "\"saved to: " (mcp-escape-string path) "\"")))
         (progn (command "_.QSAVE") (cons T "\"saved\"")))))

    ((= cmd-name "drawing-save-as-dxf")
     (progn
       (setq path (mcp-json-get-string params-json "path"))
       (if path
         (progn
           (setvar "FILEDIA" 0)
           ;; DXF asks for the precision before the file name: "" keeps the
           ;; default. An existing file asks to be replaced.
           (if (findfile path)
             (command "_.SAVEAS" "_DXF" "" path "_Y")
             (command "_.SAVEAS" "_DXF" "" path))
           (setvar "FILEDIA" 1)
           (cons T (strcat "\"" (mcp-escape-string path) "\"")))
         (cons nil "Save path required"))))

    ((= cmd-name "drawing-purge")
     (command "_.-PURGE" "_ALL" "*" "_N")
     (cons T "\"purged\""))

    ((= cmd-name "drawing-open")
     (progn
       (setq path (mcp-json-get-string params-json "path"))
       (if path
         (progn
           (setvar "FILEDIA" 0)
           (command "_.OPEN" path)
           (setvar "FILEDIA" 1)
           (cons T (strcat "\"opened: " (mcp-escape-string path) "\"")))
         (cons nil "Path required"))))

    ;; --- P&ID ---
    ((= cmd-name "pid-setup-layers")
     (if c:setup-pid-layers
       (progn (c:setup-pid-layers) (cons T "\"P&ID layers created\""))
       (cons nil "pid_tools.lsp not loaded")))

    ((= cmd-name "pid-insert-symbol")
     (mcp-cmd-pid-insert-symbol params-json))

    ((= cmd-name "pid-draw-process-line")
     (mcp-cmd-pid-draw-process-line params-json))

    ((= cmd-name "pid-connect-equipment")
     (mcp-cmd-pid-connect-equipment params-json))

    ((= cmd-name "pid-add-flow-arrow")
     (mcp-cmd-pid-add-flow-arrow params-json))

    ((= cmd-name "pid-add-equipment-tag")
     (mcp-cmd-pid-add-equipment-tag params-json))

    ((= cmd-name "pid-add-line-number")
     (mcp-cmd-pid-add-line-number params-json))

    ((= cmd-name "pid-insert-valve")
     (mcp-cmd-pid-insert-valve params-json))

    ((= cmd-name "pid-insert-instrument")
     (mcp-cmd-pid-insert-instrument params-json))

    ((= cmd-name "pid-insert-pump")
     (mcp-cmd-pid-insert-pump params-json))

    ((= cmd-name "pid-insert-tank")
     (mcp-cmd-pid-insert-tank params-json))

    ;; --- Block operations ---
    ((= cmd-name "block-list")
     (mcp-cmd-block-list))

    ((= cmd-name "block-insert")
     (mcp-cmd-block-insert params-json))

    ((= cmd-name "block-insert-with-attributes")
     (mcp-cmd-block-insert-with-attribs params-json))

    ((= cmd-name "block-get-attributes")
     (mcp-cmd-block-get-attributes params-json))

    ((= cmd-name "block-update-attribute")
     (mcp-cmd-block-update-attribute params-json))

    ((= cmd-name "block-define")
     (cons nil "block-define not available via IPC (use ezdxf backend)"))

    ;; --- Annotation ---
    ((= cmd-name "create-dimension-linear")
     (mcp-cmd-create-dimension-linear params-json))

    ((= cmd-name "create-dimension-aligned")
     (mcp-cmd-create-dimension-aligned params-json))

    ((= cmd-name "create-dimension-angular")
     (mcp-cmd-create-dimension-angular params-json))

    ((= cmd-name "create-dimension-radius")
     (mcp-cmd-create-dimension-radius params-json))

    ((= cmd-name "create-leader")
     (mcp-cmd-create-leader params-json))

    ;; --- Drawing management ---
    ((= cmd-name "drawing-create")
     (mcp-cmd-drawing-create params-json))

    ((= cmd-name "drawing-get-variables")
     (mcp-cmd-drawing-get-variables params-json))

    ((= cmd-name "drawing-plot-pdf")
     (mcp-cmd-drawing-plot-pdf params-json))

    ;; --- P&ID list symbols ---
    ((= cmd-name "pid-list-symbols")
     (mcp-cmd-pid-list-symbols params-json))

    ;; --- Unknown ---
    (t (cons nil (strcat "Unknown command: " cmd-name)))
  )
)

;; -----------------------------------------------------------------------
;; Command implementations
;; -----------------------------------------------------------------------

(defun mcp-cmd-drawing-info ( / count layers layer-list)
  "Return drawing info: entity count, layers, extents."
  (setq count 0)
  (setq ent (entnext))
  (while ent
    (setq count (1+ count))
    (setq ent (entnext ent))
  )
  (setq layer-list "")
  (setq layers (tblnext "LAYER" T))
  (while layers
    (if (> (strlen layer-list) 0)
      (setq layer-list (strcat layer-list ",\"" (cdr (assoc 2 layers)) "\""))
      (setq layer-list (strcat "\"" (cdr (assoc 2 layers)) "\""))
    )
    (setq layers (tblnext "LAYER"))
  )
  (cons T (strcat "{\"entity_count\":" (itoa count) ",\"layers\":[" layer-list "]}"))
)

(defun mcp-cmd-layer-list ( / layers layer-list name)
  "Return all layers as JSON array."
  (setq layer-list "")
  (setq layers (tblnext "LAYER" T))
  (while layers
    (setq name (cdr (assoc 2 layers)))
    (if (> (strlen layer-list) 0)
      (setq layer-list (strcat layer-list ",{\"name\":\"" name "\",\"color\":" (itoa (cdr (assoc 62 layers))) "}"))
      (setq layer-list (strcat "{\"name\":\"" name "\",\"color\":" (itoa (cdr (assoc 62 layers))) "}"))
    )
    (setq layers (tblnext "LAYER"))
  )
  (cons T (strcat "{\"layers\":[" layer-list "]}"))
)

(defun mcp-cmd-layer-create (params / name color linetype existed d)
  (setq name (mcp-json-get-string params "name"))
  (setq color (mcp-json-get-string params "color"))
  (setq linetype (mcp-json-get-string params "linetype"))
  (if (not color) (setq color "white"))
  (if (not linetype) (setq linetype "CONTINUOUS"))
  (setq existed (tblsearch "LAYER" name))
  ;; Creating an existing layer is a no-op, just like the ezdxf backend.
  ;; Defaults (or explicit create arguments) must not restyle existing geometry.
  ;; Deliberate changes belong to layer.set_properties.
  (if (not existed) (ensure_layer_exists name color linetype))
  (setq d (tblsearch "LAYER" name))
  (cons T (strcat "{\"name\":\"" (mcp-escape-string name) "\",\"color\":" (itoa (abs (cdr (assoc 62 d))))
                  ",\"linetype\":\"" (mcp-escape-string (cdr (assoc 6 d))) "\",\"created\":"
                  (if existed "false" "true") ",\"existed\":"
                  (if existed "true" "false") "}"))
)

(defun mcp-cmd-layer-set-current (params / name)
  (setq name (mcp-json-get-string params "name"))
  (setvar "CLAYER" name)
  (cons T (strcat "{\"current_layer\":\"" name "\"}"))
)

(defun mcp-cmd-create-line (params / x1 y1 x2 y2 layer)
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer
    (progn (ensure_layer_exists layer "white" "CONTINUOUS") (set_current_layer layer))
  )
  (command "_LINE" (list x1 y1 0.0) (list x2 y2 0.0) "")
  (cons T (strcat "{\"entity_type\":\"LINE\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
)

(defun mcp-cmd-create-circle (params / cx cy radius layer)
  (setq cx (mcp-json-get-number params "cx"))
  (setq cy (mcp-json-get-number params "cy"))
  (setq radius (mcp-json-get-number params "radius"))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer
    (progn (ensure_layer_exists layer "white" "CONTINUOUS") (set_current_layer layer))
  )
  (command "_CIRCLE" (list cx cy 0.0) radius)
  (cons T (strcat "{\"entity_type\":\"CIRCLE\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
)

(defun mcp-cmd-create-polyline (params / pts-str closed layer pairs pt-str cx cy verts)
  (setq pts-str (mcp-json-get-string params "points_str"))
  (setq closed (mcp-json-get-string params "closed"))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer (ensure_layer_exists layer "white" "CONTINUOUS"))
  (if (not pts-str)
    (cons nil "points_str required (format: x1,y1;x2,y2;...)")
    (progn
      (setq pairs (vl-remove-if '(lambda (s) (= s "")) (mcp-split-string pts-str ";"))
            verts nil)
      (foreach pt-str pairs
        (setq cx (atof (car (mcp-split-string pt-str ","))))
        (setq cy (atof (cadr (mcp-split-string pt-str ","))))
        (setq verts (cons (cons 10 (list cx cy)) verts))
      )
      (if (< (length verts) 2)
        (cons nil "create_polyline needs at least 2 points")
        ;; entmake instead of the PLINE command: no osnap/command-prompt side effects
        (if (entmake (append (list '(0 . "LWPOLYLINE") '(100 . "AcDbEntity")
                                   (cons 8 (if layer layer (getvar "CLAYER")))
                                   '(100 . "AcDbPolyline") (cons 90 (length verts))
                                   (cons 70 (if (= closed "1") 1 0)))
                             (reverse verts)))
          (cons T (strcat "{\"entity_type\":\"LWPOLYLINE\",\"handle\":\""
                          (cdr (assoc 5 (entget (entlast)))) "\",\"vertices\":" (itoa (length verts)) "}"))
          (cons nil "Could not create polyline")))
    )
  )
)

(defun mcp-cmd-create-rectangle (params / x1 y1 x2 y2 layer)
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer
    (progn (ensure_layer_exists layer "white" "CONTINUOUS") (set_current_layer layer))
  )
  (command "_RECTANG" (list x1 y1 0.0) (list x2 y2 0.0))
  (cons T (strcat "{\"entity_type\":\"LWPOLYLINE\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
)

(defun mcp-cmd-create-text (params / x y text height rotation layer)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq text (mcp-json-get-string params "text"))
  (setq height (mcp-json-get-number params "height"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (if (not height) (setq height 2.5))
  (if (not rotation) (setq rotation 0.0))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer
    (progn (ensure_layer_exists layer "white" "CONTINUOUS") (set_current_layer layer))
  )
  (command "_TEXT" "J" "M" (list x y 0.0) height rotation text)
  (cons T (strcat "{\"entity_type\":\"TEXT\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
)

(defun mcp-cmd-entity-count (params / layer count ent ent-data)
  (setq layer (mcp-json-get-string params "layer"))
  (setq count 0 ent (entnext))
  (while ent
    (setq ent-data (entget ent))
    (if (or (not layer) (= (cdr (assoc 8 ent-data)) layer))
      (setq count (1+ count))
    )
    (setq ent (entnext ent))
  )
  (cons T (strcat "{\"count\":" (itoa count) "}"))
)

(defun mcp-cmd-entity-list (params / layer entities ent ent-data etype handle elayer)
  (setq layer (mcp-json-get-string params "layer"))
  (setq entities "" ent (entnext))
  (while ent
    (setq ent-data (entget ent))
    (setq etype (cdr (assoc 0 ent-data)))
    (setq handle (cdr (assoc 5 ent-data)))
    (setq elayer (cdr (assoc 8 ent-data)))
    (if (or (not layer) (= elayer layer))
      (progn
        (if (> (strlen entities) 0)
          (setq entities (strcat entities ","))
        )
        (setq entities (strcat entities "{\"type\":\"" etype "\",\"handle\":\"" handle "\",\"layer\":\"" elayer "\"}"))
      )
    )
    (setq ent (entnext ent))
  )
  (cons T (strcat "{\"entities\":[" entities "]}"))
)

(defun mcp-cmd-entity-erase (params / entity-id ent)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (if (= entity-id "last")
    (progn
      (setq ent (entlast))
      (if ent (progn (entdel ent) (cons T "\"erased last entity\""))
        (cons nil "No entity to erase")))
    (progn
      (setq ent (handent entity-id))
      (if ent (progn (entdel ent) (cons T (strcat "\"erased " entity-id "\"")))
        (cons nil (strcat "Entity not found: " entity-id))))
  )
)

(defun mcp-cmd-entity-move (params / entity-id dx dy ent)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq dx (mcp-json-get-number params "dx"))
  (setq dy (mcp-json-get-number params "dy"))
  (if (= entity-id "last")
    (setq ent (entlast))
    (setq ent (handent entity-id))
  )
  (if ent
    (progn
      (command "_.MOVE" ent "" '(0 0 0) (list dx dy 0))
      (cons T "\"moved\""))
    (cons nil "Entity not found")
  )
)

;; --- Freehand LISP execution ---

(defun mcp-cmd-execute-lisp (params / code-file result old-secureload)
  (setq code-file (mcp-json-get-string params "code_file"))
  (if (not code-file)
    (cons nil "code_file parameter required")
    (if (not (findfile code-file))
      (cons nil (strcat "Code file not found: " code-file))
      (progn
        ;; Suppress SECURELOAD dialog for MCP temp files. Some builds refuse
        ;; this setvar; that must not abort the command.
        (setq old-secureload (getvar "SECURELOAD"))
        (vl-catch-all-apply 'setvar (list "SECURELOAD" 0))
        (setq result (vl-catch-all-apply 'load (list code-file)))
        (if old-secureload (vl-catch-all-apply 'setvar (list "SECURELOAD" old-secureload)))
        (if (vl-catch-all-error-p result)
          (cons nil (strcat "LISP error: " (vl-catch-all-error-message result)
                            (if (wcmatch (strcase (vl-catch-all-error-message result)) "*CANCEL*")
                              " (add the IPC directory to Options > Files > Trusted Locations)"
                              "")))
          (cons T (strcat "\"" (mcp-escape-string (vl-princ-to-string result)) "\""))
        )
      )
    )
  )
)

;; --- Drawing create implementation ---

(defun mcp-cmd-drawing-create (params / ss)
  "Reset current drawing to a clean state (erase all, purge, reset to layer 0).
   Using _.NEW would create a new document tab with a fresh LISP namespace,
   breaking the IPC dispatcher. This approach preserves the dispatcher."
  (if (setq ss (ssget "_X"))
    (progn (command "_.ERASE" ss "") (setq ss nil))
  )
  (setvar "CLAYER" "0")
  (command "_.-PURGE" "_ALL" "*" "_N")
  (cons T (strcat "{\"drawing\":\"" (mcp-escape-string (getvar "DWGNAME")) "\"}"))
)

;; --- P&ID command implementations ---

(defun mcp-cmd-pid-insert-symbol (params / category symbol x y scale rotation)
  (setq category (mcp-json-get-string params "category"))
  (setq symbol (mcp-json-get-string params "symbol"))
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq scale (mcp-json-get-number params "scale"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (if (not scale) (setq scale 1.0))
  (if (not rotation) (setq rotation 0.0))
  (if c:insert-pid-block
    (progn
      (c:insert-pid-block category symbol x y scale rotation)
      (cons T (strcat "{\"symbol\":\"" symbol "\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
    )
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-draw-process-line (params / x1 y1 x2 y2)
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (if c:draw-process-line
    (progn (c:draw-process-line x1 y1 x2 y2) (cons T "\"process line drawn\""))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-connect-equipment (params / x1 y1 x2 y2)
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (if c:connect-equipment
    (progn (c:connect-equipment x1 y1 x2 y2) (cons T "\"equipment connected\""))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-add-flow-arrow (params / x y rotation)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (if (not rotation) (setq rotation 0.0))
  (if c:add-flow-arrow
    (progn (c:add-flow-arrow x y rotation) (cons T "\"flow arrow added\""))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-add-equipment-tag (params / x y tag description)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq tag (mcp-json-get-string params "tag"))
  (setq description (mcp-json-get-string params "description"))
  (if (not description) (setq description ""))
  (if c:add-equipment-tag
    (progn (c:add-equipment-tag x y tag description) (cons T (strcat "\"tagged: " tag "\"")))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-add-line-number (params / x y line-num spec)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq line-num (mcp-json-get-string params "line_num"))
  (setq spec (mcp-json-get-string params "spec"))
  (if c:add-line-number
    (progn (c:add-line-number x y line-num spec) (cons T (strcat "\"line number: " line-num "\"")))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-insert-valve (params / x y valve-type rotation)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq valve-type (mcp-json-get-string params "valve_type"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (if (not rotation) (setq rotation 0.0))
  (if c:insert-valve-on-line
    (progn (c:insert-valve-on-line x y valve-type rotation) (cons T (strcat "\"valve: " valve-type "\"")))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-insert-instrument (params / x y inst-type rotation tag-id range-value)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq inst-type (mcp-json-get-string params "instrument_type"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (setq tag-id (mcp-json-get-string params "tag_id"))
  (setq range-value (mcp-json-get-string params "range_value"))
  (if (not rotation) (setq rotation 0.0))
  (if c:insert-instrument
    (progn
      (c:insert-instrument x y inst-type rotation)
      (if (and tag-id (> (strlen tag-id) 0))
        (c:insert-instrument-with-tag x y inst-type tag-id (if range-value range-value ""))
      )
      (cons T (strcat "\"instrument: " inst-type "\"")))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-insert-pump (params / x y pump-type rotation)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq pump-type (mcp-json-get-string params "pump_type"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (if (not rotation) (setq rotation 0.0))
  (if c:insert-pump
    (progn (c:insert-pump x y pump-type rotation) (cons T (strcat "\"pump: " pump-type "\"")))
    (cons nil "pid_tools.lsp not loaded")
  )
)

(defun mcp-cmd-pid-insert-tank (params / x y tank-type scale)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq tank-type (mcp-json-get-string params "tank_type"))
  (setq scale (mcp-json-get-number params "scale"))
  (if (not scale) (setq scale 1.0))
  (if c:insert-tank
    (progn (c:insert-tank x y tank-type scale) (cons T (strcat "\"tank: " tank-type "\"")))
    (cons nil "pid_tools.lsp not loaded")
  )
)

;; --- Additional entity creation ---

(defun mcp-cmd-create-arc (params / cx cy radius sa ea layer)
  (setq cx (mcp-json-get-number params "cx"))
  (setq cy (mcp-json-get-number params "cy"))
  (setq radius (mcp-json-get-number params "radius"))
  (setq sa (mcp-json-get-number params "start_angle"))
  (setq ea (mcp-json-get-number params "end_angle"))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer (ensure_layer_exists layer "white" "CONTINUOUS"))
  ;; entmake honours both angles (the old ARC C/start/Angle call always began at 0 deg)
  (if (entmake (list '(0 . "ARC") (cons 8 (if layer layer (getvar "CLAYER")))
                     (cons 10 (list cx cy 0.0)) (cons 40 radius)
                     (cons 50 (* pi (/ sa 180.0))) (cons 51 (* pi (/ ea 180.0)))))
    (cons T (strcat "{\"entity_type\":\"ARC\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
    (cons nil "Could not create arc (check center, radius and angles)"))
)

(defun mcp-cmd-create-ellipse (params / cx cy mx my ratio layer)
  (setq cx (mcp-json-get-number params "cx"))
  (setq cy (mcp-json-get-number params "cy"))
  (setq mx (mcp-json-get-number params "major_x"))
  (setq my (mcp-json-get-number params "major_y"))
  (setq ratio (mcp-json-get-number params "ratio"))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer (progn (ensure_layer_exists layer "white" "CONTINUOUS") (set_current_layer layer)))
  ;; (major_x, major_y) is the major-axis endpoint. The next prompt asks for the
  ;; distance from the center to the other axis, not the ratio.
  (command "_ELLIPSE" "_C" (list cx cy 0.0) (list mx my 0.0)
           (* ratio (distance (list cx cy) (list mx my))))
  (cons T (strcat "{\"entity_type\":\"ELLIPSE\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
)

(defun mcp-cmd-create-mtext (params / x y width text height layer)
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq width (mcp-json-get-number params "width"))
  (setq text (mcp-json-get-string params "text"))
  (setq height (mcp-json-get-number params "height"))
  (if (not height) (setq height 2.5))
  (setq layer (mcp-json-get-string params "layer"))
  (if layer (progn (ensure_layer_exists layer "white" "CONTINUOUS") (set_current_layer layer)))
  (command "_MTEXT" (list x y 0.0) "_H" height "_W" width text "")
  (cons T (strcat "{\"entity_type\":\"MTEXT\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
)

(defun mcp-cmd-create-hatch (params / entity-id pattern scale ang ent before after)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq pattern (mcp-json-get-string params "pattern"))
  (setq scale (mcp-json-get-number params "scale"))
  (setq ang (mcp-json-get-number params "angle"))
  (if (not pattern) (setq pattern "ANSI31"))
  (if (not scale) (setq scale 1.0))
  (if (not ang) (setq ang 0.0))
  (if (= entity-id "last")
    (setq ent (entlast))
    (setq ent (handent entity-id))
  )
  (if (not ent)
    (cons nil "Entity not found for hatching")
    (progn
      (setq before (entlast))
      ;; -HATCH is the command-line version; plain HATCH opens the ribbon/dialog
      ;; and never received the pattern. SOLID has no scale/angle prompts.
      (if (= (strcase pattern) "SOLID")
        (command "_.-HATCH" "_P" "SOLID" "_S" ent "" "")
        (command "_.-HATCH" "_P" pattern scale ang "_S" ent "" ""))
      (repeat 3 (if (= 1 (logand 1 (getvar "CMDACTIVE"))) (command)))
      (setq after (entlast))
      (if (and after (not (equal after before)) (= (cdr (assoc 0 (entget after))) "HATCH"))
        (cons T (strcat "{\"entity_type\":\"HATCH\",\"handle\":\"" (cdr (assoc 5 (entget after))) "\"}"))
        (cons nil "Hatch was not created (is the boundary a closed polyline/circle?)")))
  )
)

;; --- Entity query: get ---

(defun mcp-cmd-entity-get (params / entity-id ent ent-data etype handle elayer result
                                    vpts vbulges flag is-closed len sub-ent sub-data pair)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (if (= entity-id "last")
    (setq ent (entlast))
    (setq ent (handent entity-id))
  )
  (if (not ent)
    (cons nil (strcat "Entity not found: " entity-id))
    (progn
      (setq ent-data (entget ent))
      (setq etype (cdr (assoc 0 ent-data)))
      (setq handle (cdr (assoc 5 ent-data)))
      (setq elayer (cdr (assoc 8 ent-data)))
      (cond
        ;; HATCH has its own JSON builder (needs the raw group-code sequence,
        ;; not just assoc lookups) — return it directly.
        ((= etype "HATCH")
         (cons T (mcp-hatch-get-json ent ent-data handle elayer)))
        (t
         (progn
           (setq result (strcat "{\"type\":\"" etype "\",\"handle\":\"" handle "\",\"layer\":\"" elayer "\""))
           ;; Add type-specific info
           (cond
             ((= etype "LINE")
              (setq result (strcat result
                ",\"start\":[" (rtos (car (cdr (assoc 10 ent-data))) 2 6) "," (rtos (cadr (cdr (assoc 10 ent-data))) 2 6) "]"
                ",\"end\":[" (rtos (car (cdr (assoc 11 ent-data))) 2 6) "," (rtos (cadr (cdr (assoc 11 ent-data))) 2 6) "]")))
             ((= etype "CIRCLE")
              (setq result (strcat result
                ",\"center\":[" (rtos (car (cdr (assoc 10 ent-data))) 2 6) "," (rtos (cadr (cdr (assoc 10 ent-data))) 2 6) "]"
                ",\"radius\":" (rtos (cdr (assoc 40 ent-data)) 2 6))))
             ((= etype "LWPOLYLINE")
              (progn
                ;; Each vertex is a group 10 followed (later) by its bulge, group 42.
                (setq vpts '() vbulges '())
                (foreach pair ent-data
                  (cond
                    ((= (car pair) 10)
                     (setq vpts (cons (cdr pair) vpts) vbulges (cons 0.0 vbulges)))
                    ((and (= (car pair) 42) vbulges)
                     (setq vbulges (cons (cdr pair) (cdr vbulges))))
                  )
                )
                (setq vpts (reverse vpts) vbulges (reverse vbulges))
                (setq flag (cdr (assoc 70 ent-data)))
                (if (not flag) (setq flag 0))
                (setq is-closed (= 1 (logand flag 1)))
                (setq result (strcat result (mcp-polyline-json ent vpts vbulges is-closed)))
              ))
             ((= etype "POLYLINE")
              (progn
                (setq flag (cdr (assoc 70 ent-data)))
                (if (not flag) (setq flag 0))
                (setq is-closed (= 1 (logand flag 1)))
                (if (/= 0 (logand flag 80))
                  ;; 16 = 3D polygon mesh, 64 = polyface mesh
                  (setq result (strcat result
                    ",\"unsupported\":true,\"reason\":\"polyface or polygon mesh: no polyline length or area\""))
                  (progn
                    ;; Skip spline-frame control points (vertex flag 16).
                    (setq vpts '() vbulges '() sub-ent (entnext ent))
                    (while sub-ent
                      (setq sub-data (entget sub-ent))
                      (if (and (= (cdr (assoc 0 sub-data)) "VERTEX")
                               (= 0 (logand 16 (if (assoc 70 sub-data) (cdr (assoc 70 sub-data)) 0))))
                        (setq vpts (cons (cdr (assoc 10 sub-data)) vpts)
                              vbulges (cons (if (assoc 42 sub-data) (cdr (assoc 42 sub-data)) 0.0) vbulges))
                      )
                      (if (= (cdr (assoc 0 sub-data)) "SEQEND")
                        (setq sub-ent nil)
                        (setq sub-ent (entnext sub-ent))
                      )
                    )
                    (setq vpts (reverse vpts) vbulges (reverse vbulges))
                    (if (= 8 (logand flag 8))
                      ;; 3D polyline: straight segments, no area.
                      (progn
                        (setq len (mcp-native-length ent))
                        (if (null len) (setq len (mcp-polyline3d-length vpts is-closed)))
                        (setq result (strcat result
                          ",\"points\":" (mcp-points3-to-json vpts)
                          ",\"closed\":" (if is-closed "true" "false")
                          ",\"length\":" (rtos len 2 6)
                          ",\"area\":null,\"area_note\":\"not applicable to a 3D polyline\"")))
                      (setq result (strcat result (mcp-polyline-json ent vpts vbulges is-closed)))
                    )
                  )
                )
              ))
           )
           (setq result (strcat result "}"))
           (cons T result)
         )
        )
      )
    )
  )
)

;; --- Entity modification commands ---

(defun mcp-cmd-entity-copy (params / entity-id dx dy ent new-handle)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq dx (mcp-json-get-number params "dx"))
  (setq dy (mcp-json-get-number params "dy"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (if ent
    (progn
      (command "_.COPY" ent "" '(0 0 0) (list dx dy 0))
      (setq new-handle (cdr (assoc 5 (entget (entlast)))))
      (cons T (strcat "{\"handle\":\"" new-handle "\"}")))
    (cons nil "Entity not found")
  )
)

(defun mcp-cmd-entity-rotate (params / entity-id cx cy angle ent)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq cx (mcp-json-get-number params "cx"))
  (setq cy (mcp-json-get-number params "cy"))
  (setq angle (mcp-json-get-number params "angle"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (if ent
    (progn (command "_.ROTATE" ent "" (list cx cy 0) angle) (cons T "\"rotated\""))
    (cons nil "Entity not found")
  )
)

(defun mcp-cmd-entity-scale (params / entity-id cx cy factor ent)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq cx (mcp-json-get-number params "cx"))
  (setq cy (mcp-json-get-number params "cy"))
  (setq factor (mcp-json-get-number params "factor"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (if ent
    (progn (command "_.SCALE" ent "" (list cx cy 0) factor) (cons T "\"scaled\""))
    (cons nil "Entity not found")
  )
)

(defun mcp-cmd-entity-mirror (params / entity-id x1 y1 x2 y2 ent new-handle)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (if ent
    (progn
      (command "_.MIRROR" ent "" (list x1 y1 0) (list x2 y2 0) "_N")
      (setq new-handle (cdr (assoc 5 (entget (entlast)))))
      (cons T (strcat "{\"handle\":\"" new-handle "\"}")))
    (cons nil "Entity not found")
  )
)

(defun mcp-cmd-entity-offset (params / entity-id distance ent new-handle)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq distance (mcp-json-get-number params "distance"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (if ent
    (progn
      (command "_.OFFSET" distance ent (list 0 0 0) "")
      (setq new-handle (cdr (assoc 5 (entget (entlast)))))
      (cons T (strcat "{\"handle\":\"" new-handle "\"}")))
    (cons nil "Entity not found")
  )
)

(defun mcp-cmd-entity-array (params / entity-id rows cols row-dist col-dist ent)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq rows (fix (mcp-json-get-number params "rows")))
  (setq cols (fix (mcp-json-get-number params "cols")))
  (setq row-dist (mcp-json-get-number params "row_dist"))
  (setq col-dist (mcp-json-get-number params "col_dist"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (cond
    ((not ent) (cons nil "Entity not found"))
    ((or (< rows 1) (< cols 1)) (cons nil "rows and cols must be at least 1"))
    (T
     ;; ARRAY is associative and grip-driven since 2012; -ARRAY keeps the
     ;; classic prompts. Row distance is asked only when rows > 1, column
     ;; distance only when cols > 1; a 1 x 1 array asks neither.
     (if (or (> rows 1) (> cols 1))
       (progn
         (command "_.-ARRAY" ent "" "_R" rows cols)
         (if (> rows 1) (command row-dist))
         (if (> cols 1) (command col-dist))))
     (cons T (strcat "{\"rows\":" (itoa rows) ",\"cols\":" (itoa cols) "}")))
  )
)

(defun mcp-cmd-entity-fillet (params / id1 id2 radius ent1 ent2)
  (setq id1 (mcp-json-get-string params "id1"))
  (setq id2 (mcp-json-get-string params "id2"))
  (setq radius (mcp-json-get-number params "radius"))
  (setq ent1 (handent id1))
  (setq ent2 (handent id2))
  (if (and ent1 ent2)
    (progn
      (command "_.FILLET" "_R" radius)
      (command "_.FILLET" ent1 ent2)
      (cons T "\"filleted\""))
    (cons nil "One or both entities not found")
  )
)

(defun mcp-cmd-entity-chamfer (params / id1 id2 dist1 dist2 ent1 ent2)
  (setq id1 (mcp-json-get-string params "id1"))
  (setq id2 (mcp-json-get-string params "id2"))
  (setq dist1 (mcp-json-get-number params "dist1"))
  (setq dist2 (mcp-json-get-number params "dist2"))
  (setq ent1 (handent id1))
  (setq ent2 (handent id2))
  (if (and ent1 ent2)
    (progn
      (command "_.CHAMFER" "_D" dist1 dist2)
      (command "_.CHAMFER" ent1 ent2)
      (cons T "\"chamfered\""))
    (cons nil "One or both entities not found")
  )
)

;; --- Layer operations ---

(defun mcp-cmd-layer-set-properties (params / name color linetype lineweight d)
  (setq name (mcp-json-get-string params "name"))
  (setq color (mcp-json-get-string params "color"))
  (setq linetype (mcp-json-get-string params "linetype"))
  (setq lineweight (mcp-json-get-string params "lineweight"))
  (if (not (tblsearch "LAYER" name))
    (cons nil (strcat "Layer not found: " name))
    (progn
      (mcp-layer-apply name color linetype lineweight)
      (setq d (tblsearch "LAYER" name))
      (cons T (strcat "{\"name\":\"" (mcp-escape-string name) "\",\"color\":" (itoa (abs (cdr (assoc 62 d))))
                      ",\"linetype\":\"" (mcp-escape-string (cdr (assoc 6 d))) "\"}"))))
)

(defun mcp-cmd-layer-freeze (params / name)
  (setq name (mcp-json-get-string params "name"))
  (command "_.-LAYER" "_FREEZE" name "")
  (cons T (strcat "{\"name\":\"" name "\",\"frozen\":true}"))
)

(defun mcp-cmd-layer-thaw (params / name)
  (setq name (mcp-json-get-string params "name"))
  (command "_.-LAYER" "_THAW" name "")
  (cons T (strcat "{\"name\":\"" name "\",\"frozen\":false}"))
)

(defun mcp-cmd-layer-lock (params / name)
  (setq name (mcp-json-get-string params "name"))
  (command "_.-LAYER" "_LOCK" name "")
  (cons T (strcat "{\"name\":\"" name "\",\"locked\":true}"))
)

(defun mcp-cmd-layer-unlock (params / name)
  (setq name (mcp-json-get-string params "name"))
  (command "_.-LAYER" "_UNLOCK" name "")
  (cons T (strcat "{\"name\":\"" name "\",\"locked\":false}"))
)

;; --- Block operations (insert-with-attributes, get-attributes, update-attribute) ---

(defun mcp-insert-block (name x y scale rotation / old-attreq before)
  "Insert a block with no attribute or scale prompts. Returns the INSERT ename, or nil."
  (setq old-attreq (getvar "ATTREQ") before (entlast))
  (setvar "ATTREQ" 0)
  ;; Preset scale and rotation before the point so no prompt follows it, for
  ;; uniformly and freely scaled blocks alike.
  (command "_.-INSERT" name "_S" scale "_R" rotation (list x y 0.0))
  (setvar "ATTREQ" old-attreq)
  (if (not (equal before (entlast))) (entlast))
)

(defun mcp-json-string-end (json pos / len)
  "1-based position of the closing quote of the JSON string starting at POS."
  (setq len (strlen json))
  (while (and (<= pos len) (/= (substr json pos 1) "\""))
    (setq pos (if (= (substr json pos 1) "\\") (+ pos 2) (1+ pos))))
  pos
)

(defun mcp-json-get-flat-object (json key / pos len ch k v start pairs)
  "Pairs (KEY . value) of the flat object under KEY; non-string values as literal text."
  (if (setq pos (vl-string-search (strcat "\"" key "\"") json))
    (progn
      (setq pos (vl-string-search ":" json (+ pos (strlen key) 2)) len (strlen json))
      (if pos (setq pos (+ pos 2)))
      (while (and pos (<= pos len) (member (substr json pos 1) '(" " "\t" "\n" "\r")))
        (setq pos (1+ pos)))
      (if (and pos (= (substr json pos 1) "{"))
        (progn
          (setq pos (1+ pos))
          (while (and (<= pos len) (/= (setq ch (substr json pos 1)) "}"))
            (if (= ch "\"")
              (progn
                (setq k (mcp-json-parse-string-at json (1+ pos))
                      pos (vl-string-search ":" json (mcp-json-string-end json (1+ pos)))
                      pos (+ pos 2))
                (while (member (substr json pos 1) '(" " "\t" "\n" "\r")) (setq pos (1+ pos)))
                (if (= (substr json pos 1) "\"")
                  (setq v (mcp-json-parse-string-at json (1+ pos))
                        pos (1+ (mcp-json-string-end json (1+ pos))))
                  (progn
                    (setq start pos)
                    (while (and (<= pos len) (not (member (substr json pos 1) '("," "}"))))
                      (setq pos (1+ pos)))
                    (setq v (vl-string-trim " \t\n\r" (substr json start (- pos start))))))
                (setq pairs (cons (cons k v) pairs)))
              (setq pos (1+ pos)))))))
  )
  (reverse pairs)
)

(defun mcp-cmd-block-insert-with-attribs (params / name x y scale rotation ent pair)
  (setq name (mcp-json-get-string params "name"))
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq scale (mcp-json-get-number params "scale"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (if (not scale) (setq scale 1.0))
  (if (not rotation) (setq rotation 0.0))
  (if (tblsearch "BLOCK" name)
    (progn
      (if (setq ent (mcp-insert-block name x y scale rotation))
        (progn
          ;; Fill attributes from {"TAG": "value", ...}; tags match case-insensitively
          (foreach pair (mcp-json-get-flat-object params "attributes")
            (set_attribute_value ent (car pair) (cdr pair)))
          (cons T (strcat "{\"entity_type\":\"INSERT\",\"handle\":\"" (cdr (assoc 5 (entget ent))) "\"}")))
        (cons nil (strcat "Block '" name "' was not inserted"))))
    (cons nil (strcat "Block '" name "' not found"))
  )
)

(defun mcp-cmd-block-get-attributes (params / entity-id ent sub-ent ent-data attribs)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (if (not ent)
    (cons nil "Entity not found")
    (progn
      (setq attribs "" sub-ent (entnext ent))
      (while sub-ent
        (setq ent-data (entget sub-ent))
        (if (= (cdr (assoc 0 ent-data)) "ATTRIB")
          (progn
            (if (> (strlen attribs) 0) (setq attribs (strcat attribs ",")))
            (setq attribs (strcat attribs "\"" (cdr (assoc 2 ent-data)) "\":\"" (mcp-escape-string (cdr (assoc 1 ent-data))) "\""))
          )
        )
        (if (= (cdr (assoc 0 ent-data)) "SEQEND")
          (setq sub-ent nil)
          (setq sub-ent (entnext sub-ent))
        )
      )
      (cons T (strcat "{\"attributes\":{" attribs "}}"))
    )
  )
)

(defun mcp-cmd-block-update-attribute (params / entity-id tag value ent)
  (setq entity-id (mcp-json-get-string params "entity_id"))
  (setq tag (mcp-json-get-string params "tag"))
  (setq value (mcp-json-get-string params "value"))
  (if (= entity-id "last") (setq ent (entlast)) (setq ent (handent entity-id)))
  (if (not ent)
    (cons nil "Entity not found")
    (progn
      (if c:update-block-attribute
        (progn (c:update-block-attribute ent tag value)
               (cons T (strcat "{\"tag\":\"" tag "\",\"value\":\"" (mcp-escape-string value) "\"}")))
        ;; Inline fallback if attribute_tools.lsp not loaded
        (progn
          (set_attribute_value ent tag value)
          (cons T (strcat "{\"tag\":\"" tag "\",\"value\":\"" (mcp-escape-string value) "\"}")))
      )
    )
  )
)

;; --- Annotation commands ---

(defun mcp-cmd-create-dimension-linear (params / x1 y1 x2 y2 dim-x dim-y)
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (setq dim-x (mcp-json-get-number params "dim_x"))
  (setq dim-y (mcp-json-get-number params "dim_y"))
  (command "_.DIMLINEAR" (list x1 y1 0) (list x2 y2 0) (list dim-x dim-y 0))
  (cons T "{\"entity_type\":\"DIMENSION\"}")
)

(defun mcp-cmd-create-dimension-aligned (params / x1 y1 x2 y2 offset)
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (setq offset (mcp-json-get-number params "offset"))
  ;; Place dimension line at offset distance
  (command "_.DIMALIGNED" (list x1 y1 0) (list x2 y2 0)
    (list (+ (/ (+ x1 x2) 2.0) offset) (+ (/ (+ y1 y2) 2.0) offset) 0))
  (cons T "{\"entity_type\":\"DIMENSION\"}")
)

(defun mcp-cmd-create-dimension-angular (params / cx cy x1 y1 x2 y2)
  (setq cx (mcp-json-get-number params "cx"))
  (setq cy (mcp-json-get-number params "cy"))
  (setq x1 (mcp-json-get-number params "x1"))
  (setq y1 (mcp-json-get-number params "y1"))
  (setq x2 (mcp-json-get-number params "x2"))
  (setq y2 (mcp-json-get-number params "y2"))
  (command "_.DIMANGULAR" (list cx cy 0) (list x1 y1 0) (list x2 y2 0) "")
  (cons T "{\"entity_type\":\"DIMENSION\"}")
)

(defun mcp-cmd-create-dimension-radius (params / cx cy radius angle px py)
  (setq cx (mcp-json-get-number params "cx"))
  (setq cy (mcp-json-get-number params "cy"))
  (setq radius (mcp-json-get-number params "radius"))
  (setq angle (mcp-json-get-number params "angle"))
  ;; Need a circle/arc entity first, use entity at center
  (setq px (+ cx (* radius (cos (* angle (/ pi 180.0))))))
  (setq py (+ cy (* radius (sin (* angle (/ pi 180.0))))))
  (command "_.DIMRADIUS" (list px py 0) "")
  (cons T "{\"entity_type\":\"DIMENSION\"}")
)

(defun mcp-cmd-create-leader (params / text pts-str pairs pt-str)
  (setq text (mcp-json-get-string params "text"))
  (setq pts-str (mcp-json-get-string params "points_str"))
  (if (not pts-str)
    (cons nil "points_str required (format: x1,y1;x2,y2;...)")
    (progn
      (command "_.LEADER")
      (setq pairs (mcp-split-string pts-str ";"))
      (foreach pt-str pairs
        (command (list (atof (car (mcp-split-string pt-str ",")))
                       (atof (cadr (mcp-split-string pt-str ","))) 0))
      )
      (command "" text "")
      (cons T "{\"entity_type\":\"LEADER\"}")
    )
  )
)

;; --- Drawing management ---

(defun mcp-cmd-drawing-get-variables (params / names-str result var-list var-name var-val first-var)
  (setq names-str (mcp-json-get-string params "names_str"))
  (if (or (not names-str) (= names-str ""))
    ;; Default set when no specific names requested
    (progn
      (setq result "{")
      (setq result (strcat result "\"ACADVER\":\"" (getvar "ACADVER") "\""))
      (setq result (strcat result ",\"DWGNAME\":\"" (mcp-escape-string (getvar "DWGNAME")) "\""))
      (setq result (strcat result ",\"CLAYER\":\"" (getvar "CLAYER") "\""))
      (setq result (strcat result "}"))
      (cons T result)
    )
    ;; Parse semicolon-delimited variable names
    (progn
      (setq var-list (mcp-split-string names-str ";"))
      (setq result "{" first-var T)
      (foreach var-name var-list
        (setq var-val (getvar var-name))
        (if (not first-var) (setq result (strcat result ",")))
        (setq first-var nil)
        (if (not var-val)
          (setq result (strcat result "\"" var-name "\":null"))
          (cond
            ((= (type var-val) 'STR)
             (setq result (strcat result "\"" var-name "\":\"" (mcp-escape-string var-val) "\"")))
            ((= (type var-val) 'INT)
             (setq result (strcat result "\"" var-name "\":" (itoa var-val))))
            ((= (type var-val) 'REAL)
             (setq result (strcat result "\"" var-name "\":" (rtos var-val 2 6))))
            (t
             (setq result (strcat result "\"" var-name "\":\"" (mcp-escape-string (vl-princ-to-string var-val)) "\"")))
          )
        )
      )
      (setq result (strcat result "}"))
      (cons T result)
    )
  )
)

(defun mcp-cmd-drawing-plot-pdf (params / path)
  (setq path (mcp-json-get-string params "path"))
  (if path
    (progn
      (command "_.-PLOT" "_Y" "" "DWG To PDF.pc3"
        "ANSI_A_(8.50_x_11.00_Inches)" "_Inches" "_Landscape"
        "_N" "_Extents" "_Fit" "_Y" "acad.ctb" "_Y" "_N" "_Y" path "_Y")
      (cons T (strcat "{\"path\":\"" (mcp-escape-string path) "\"}")))
    (cons nil "Plot path required")
  )
)

;; --- P&ID list symbols ---

(defun mcp-cmd-pid-list-symbols (params / category dir-path files result)
  (setq category (mcp-json-get-string params "category"))
  (setq dir-path (strcat "C:/PIDv4-CTO/" category "/"))
  (setq files (vl-directory-files dir-path "*.dwg" 1))
  (setq result "")
  (if files
    (foreach f files
      (if (> (strlen result) 0) (setq result (strcat result ",")))
      ;; Remove .dwg extension
      (setq result (strcat result "\"" (substr f 1 (- (strlen f) 4)) "\""))
    )
  )
  (cons T (strcat "{\"category\":\"" category "\",\"symbols\":[" result "],\"count\":" (itoa (length (if files files '()))) "}"))
)

;; --- Block operations ---

(defun mcp-cmd-block-list ( / blk block-list)
  (setq block-list "" blk (tblnext "BLOCK" T))
  (while blk
    (if (not (= (substr (cdr (assoc 2 blk)) 1 1) "*"))
      (progn
        (if (> (strlen block-list) 0)
          (setq block-list (strcat block-list ",\"" (cdr (assoc 2 blk)) "\""))
          (setq block-list (strcat "\"" (cdr (assoc 2 blk)) "\""))
        )
      )
    )
    (setq blk (tblnext "BLOCK"))
  )
  (cons T (strcat "{\"blocks\":[" block-list "]}"))
)

(defun mcp-cmd-block-insert (params / name x y scale rotation block-id ent)
  (setq name (mcp-json-get-string params "name"))
  (setq x (mcp-json-get-number params "x"))
  (setq y (mcp-json-get-number params "y"))
  (setq scale (mcp-json-get-number params "scale"))
  (setq rotation (mcp-json-get-number params "rotation"))
  (setq block-id (mcp-json-get-string params "block_id"))
  (if (not scale) (setq scale 1.0))
  (if (not rotation) (setq rotation 0.0))
  (if (tblsearch "BLOCK" name)
    (progn
      (if (setq ent (mcp-insert-block name x y scale rotation))
        (progn
          (if (and block-id (> (strlen block-id) 0))
            (set_attribute_value ent "ID" block-id)
          )
          (cons T (strcat "{\"entity_type\":\"INSERT\",\"handle\":\"" (cdr (assoc 5 (entget ent))) "\"}")))
        (cons nil (strcat "Block '" name "' was not inserted")))
    )
    (cons nil (strcat "Block '" name "' not found"))
  )
)

;; -----------------------------------------------------------------------
;; Main dispatcher — called by "(c:mcp-dispatch)" from Python
;; -----------------------------------------------------------------------

;; Protocol 3 uses an exclusive mkdir fence before either side can move READY.
;; Windows can report success for two competing renames of the same source.
;; Keep the decision directory forever, even if the winning process crashes.
(defun mcp-claim-request (prefix / ready claimed cancelled result-file decision)
  (setq ready (strcat prefix ".ready.json") claimed (strcat prefix ".claimed.json")
        cancelled (strcat prefix ".cancelled.json") result-file (strcat prefix ".result.json")
        decision (strcat prefix ".decision"))
  (and (findfile ready) (vl-mkdir decision)
       (not (findfile claimed)) (not (findfile cancelled)) (not (findfile result-file))
       (vl-file-rename ready claimed)))
(defun mcp-dispatch-v3 (request-id / prefix ready claimed result-file json-text
                                  cmd-name result old-osmode old-cmdecho)
  (if (and (= (type request-id) 'STR) (= (strlen request-id) 12)
           (= "" (vl-string-trim "0123456789abcdef" request-id)))
    (progn
      (setq prefix (strcat *mcp-ipc-dir* "pcad-v3-" request-id)
            ready (strcat prefix ".ready.json")
            claimed (strcat prefix ".claimed.json")
            result-file (strcat prefix ".result.json"))
      (if (mcp-claim-request prefix)
        (progn
          (setq json-text (mcp-read-file-lines claimed))
          (cond
            ((or (not json-text)
                 (not (and (numberp (mcp-json-get-number json-text "protocol"))
                           (= (mcp-json-get-number json-text "protocol") 3)))
                 (not (equal (mcp-json-get-string json-text "request_id") request-id)))
             (setq result (cons nil "IPC_INVALID_ENVELOPE")))
            ((/= 0 (logand 1 (getvar "CMDACTIVE")))
             (setq result (cons nil "AUTOCAD_COMMAND_ACTIVE")))
            (T
             (setq cmd-name (mcp-json-get-string json-text "command")
                   old-osmode (getvar "OSMODE") old-cmdecho (getvar "CMDECHO"))
             (setvar "OSMODE" 0)
             (setvar "CMDECHO" 0)
             (setq result (vl-catch-all-apply 'mcp-dispatch-command (list cmd-name json-text)))
             ;; Only cleanup commands started by this request; entry was idle.
             (repeat 4 (if (= 1 (logand 1 (getvar "CMDACTIVE"))) (command)))
             (setvar "OSMODE" old-osmode)
             (setvar "CMDECHO" old-cmdecho)
             (if (vl-catch-all-error-p result)
               (setq result (cons nil (vl-catch-all-error-message result))))))
          (if (car result)
            (mcp-write-result result-file request-id T (cdr result) nil)
            (mcp-write-result result-file request-id nil nil (cdr result)))
          ;; Keep claim and result as evidence, including after a Python timeout.
        )
      )
    )
  )
  (princ)
)

(defun c:mcp-dispatch ( / cmd-files cmd-file json-text request-id cmd-name params-str result result-file old-osmode old-cmdecho)
  "Find pending command file, dispatch, write result."
  ;; Find first pending command file
  (setq cmd-files (vl-directory-files *mcp-ipc-dir* "autocad_mcp_cmd_*.json" 1))
  (if (not cmd-files)
    (progn (princ "\nMCP: No pending commands") (princ))
    (progn
      ;; Process first command
      (setq cmd-file (strcat *mcp-ipc-dir* (car cmd-files)))
      (setq json-text (mcp-read-file-lines cmd-file))
      ;; Claim the command right away: Python treats the file's disappearance as
      ;; "dispatcher is alive", even if the command itself takes a while.
      (vl-file-delete cmd-file)

      (if (not json-text)
        (princ "\nMCP: Cannot read command file")
        (progn
          ;; Parse command
          (setq request-id (mcp-json-get-string json-text "request_id"))
          (setq cmd-name (mcp-json-get-string json-text "command"))

          (if (not cmd-name)
            (princ "\nMCP: No command in payload")
            (progn
              (princ (strcat "\nMCP: Dispatching " cmd-name " [" request-id "]"))

              ;; Execute via whitelist dispatcher. Running object snaps would
              ;; pull command-line points onto nearby geometry, and echo slows
              ;; long batches, so both are off while a command runs.
              (setq old-osmode (getvar "OSMODE") old-cmdecho (getvar "CMDECHO"))
              (setvar "OSMODE" 0)
              (setvar "CMDECHO" 0)
              (setq result
                (vl-catch-all-apply
                  'mcp-dispatch-command
                  (list cmd-name json-text)
                )
              )
              ;; Leave no half-finished command behind
              (repeat 4 (if (= 1 (logand 1 (getvar "CMDACTIVE"))) (command)))
              (setvar "OSMODE" old-osmode)
              (setvar "CMDECHO" old-cmdecho)

              ;; Handle error from vl-catch-all-apply
              (if (vl-catch-all-error-p result)
                (setq result (cons nil (vl-catch-all-error-message result)))
              )

              ;; Write result
              (setq result-file (strcat *mcp-ipc-dir* "autocad_mcp_result_" request-id ".json"))
              (if (car result)
                (mcp-write-result result-file request-id T (cdr result) nil)
                (mcp-write-result result-file request-id nil nil (cdr result))
              )

              (princ (strcat "\nMCP: Done " cmd-name))
            )
          )

          ;; Clean up command file
          (vl-file-delete cmd-file)
        )
      )
    )
  )
  (princ)
)

;; -----------------------------------------------------------------------
;; Utility helpers (defined if not already loaded from external files)
;; -----------------------------------------------------------------------

(setq *mcp-color-names*
  '(("RED" . 1) ("YELLOW" . 2) ("GREEN" . 3) ("CYAN" . 4) ("BLUE" . 5)
    ("MAGENTA" . 6) ("WHITE" . 7) ("BLACK" . 7) ("GRAY" . 8) ("GREY" . 8)
    ("VERMELHO" . 1) ("AMARELO" . 2) ("VERDE" . 3) ("CIANO" . 4) ("AZUL" . 5)
    ("BRANCO" . 7) ("CINZA" . 8)))

(defun mcp-color->int (color / n)
  "Accept an ACI number (1-255, as number or string) or a color name."
  (cond
    ((numberp color) (fix color))
    ((/= (type color) 'STR) 7)
    ((and (setq n (distof color)) (<= 1 n 255)) (fix n))
    ((assoc (strcase color) *mcp-color-names*) (cdr (assoc (strcase color) *mcp-color-names*)))
    (t 7)
  )
)

(defun mcp-lin-read-def (path lt / fp line desc pattern found)
  "Find *LT in a .lin file. Returns (description . pattern-string) or nil."
  (if (setq fp (open path "r"))
    (progn
      (while (and (not pattern) (setq line (read-line fp)))
        (setq line (vl-string-trim " \t" line))
        (cond
          (found
           (if (and (> (strlen line) 1) (/= (substr line 1 1) ";"))
             (setq pattern line)))
          ((= (strcase (substr line 1 (+ (strlen lt) 2))) (strcat "*" (strcase lt) ","))
           (setq found T desc (substr line (+ (strlen lt) 3))))
        )
      )
      (close fp)
      (if pattern (cons desc pattern))
    )
  )
)

(defun mcp-entmake-simple-linetype (lt def / parts dashes total)
  "Create LT from a simple .lin pattern line (\"A,12.7,-6.35\"). Complex
   linetypes (with [shape/text] elements) are not handled and return nil."
  (if (and def (not (vl-string-search "[" (cdr def))))
    (progn
      (setq parts (mcp-split-string (cdr def) ","))
      (if (= (strcase (vl-string-trim " " (car parts))) "A") (setq parts (cdr parts)))
      (setq dashes (mapcar 'atof parts)
            total (apply '+ (mapcar 'abs dashes)))
      (entmake (append
                 (list '(0 . "LTYPE") '(100 . "AcDbSymbolTableRecord") '(100 . "AcDbLinetypeTableRecord")
                       (cons 2 lt) '(70 . 0) (cons 3 (car def)) '(72 . 65)
                       (cons 73 (length dashes)) (cons 40 total))
                 (apply 'append (mapcar '(lambda (d) (list (cons 49 d) '(74 . 0))) dashes))))
    )
  )
)

;; Localized AutoCAD versions ship .lin files with translated names
;; (pt-BR: DASHED is TRACEJADA). English base name -> pt-BR base name.
(setq *mcp-linetype-aliases*
  (list '("BORDER" . "BORDA") '("CENTER" . "CENTRO") (cons "DASHDOT" (strcat "TRA" (chr 199) "OPONTO"))
        '("DASHED" . "TRACEJADA") '("DIVIDE" . "DIVISA") '("DOT" . "PONTO")
        '("HIDDEN" . "OCULTA") '("PHANTOM" . "FANTASMA")))

(defun mcp-linetype-alias (lt / u base suffix)
  "Translated name for a standard English linetype (keeps 2 / X2 suffix), or nil."
  (setq u (strcase lt) suffix "")
  (cond ((wcmatch u "*X2") (setq base (substr u 1 (- (strlen u) 2)) suffix "X2"))
        ((wcmatch u "*2") (setq base (substr u 1 (1- (strlen u))) suffix "2"))
        (t (setq base u)))
  (if (assoc base *mcp-linetype-aliases*)
    (strcat (cdr (assoc base *mcp-linetype-aliases*)) suffix))
)

(defun mcp-ensure-linetype (lt / path old-filedia def)
  "Make sure linetype LT exists, loading it from the standard .lin files.
   Returns the linetype name to use (falls back to Continuous)."
  (cond
    ((or (null lt) (= (strcase lt) "CONTINUOUS") (= (strcase lt) "BYLAYER")) "Continuous")
    ((tblsearch "LTYPE" lt) (cdr (assoc 2 (tblsearch "LTYPE" lt))))
    (t
     ;; -LINETYPE _Load does not load anything when driven from AutoLISP here,
     ;; so read the definition from the .lin file and entmake it.
     ;; The requested name is kept even when the definition comes from a
     ;; translated alias, so callers always get the name they asked for.
     (foreach f '("acadiso.lin" "acad.lin" "acadltiso.lin" "acadlt.lin")
       (if (and (not (tblsearch "LTYPE" lt)) (setq path (findfile f)))
         (progn
           (setq def (mcp-lin-read-def path lt))
           (if (and (not def) (mcp-linetype-alias lt))
             (setq def (mcp-lin-read-def path (mcp-linetype-alias lt))))
           (mcp-entmake-simple-linetype (strcase lt) def)
         )
       )
     )
     ;; Complex linetypes: fall back to the command (FILEDIA off so it cannot open a dialog)
     (if (and (not (tblsearch "LTYPE" lt)) (setq path (findfile "acadiso.lin")))
       (progn
         (setq old-filedia (getvar "FILEDIA"))
         (setvar "FILEDIA" 0)
         (command "_.-LINETYPE" "_L" lt path "")
         (repeat 3 (if (= 1 (logand 1 (getvar "CMDACTIVE"))) (command)))
         (setvar "FILEDIA" old-filedia)
       )
     )
     (if (tblsearch "LTYPE" lt) (cdr (assoc 2 (tblsearch "LTYPE" lt))) "Continuous"))
  )
)

(defun mcp-layer-apply (name color linetype lineweight / d lw)
  "Set color / linetype / lineweight on an existing layer record via entmod."
  (setq d (entget (tblobjname "LAYER" name)))
  (if color
    (setq d (subst (cons 62 (* (if (minusp (cdr (assoc 62 d))) -1 1) (mcp-color->int color)))
                   (assoc 62 d) d)))
  (if linetype
    (setq d (subst (cons 6 (mcp-ensure-linetype linetype)) (assoc 6 d) d)))
  (if lineweight
    (progn
      (setq lw (if (wcmatch (strcase lineweight) "DEFAULT,PADR*") -3 (distof lineweight)))
      (if (and lw (> lw 0) (< lw 3)) (setq lw (* lw 100)))  ; mm -> hundredths of mm
      (if lw
        (progn
          (setq lw (fix (if (minusp lw) lw (+ lw 0.5))))
          (setq d (if (assoc 370 d)
                    (subst (cons 370 lw) (assoc 370 d) d)
                    (append d (list (cons 370 lw)))))))))
  (entmod d)
)

;; Always (re)define: an older buggy version may still be loaded in the session.
(defun ensure_layer_exists (name color linetype)
  "Create layer NAME with COLOR and LINETYPE if it doesn't exist."
  (if (not (tblsearch "LAYER" name))
    (entmake (list '(0 . "LAYER") '(100 . "AcDbSymbolTableRecord") '(100 . "AcDbLayerTableRecord")
                   (cons 2 name) '(70 . 0) (cons 62 (mcp-color->int color))
                   (cons 6 (mcp-ensure-linetype linetype))))
  )
)

(if (not set_current_layer)
  (defun set_current_layer (name)
    "Set a layer as current."
    (setvar "CLAYER" name)
  )
)

(if (not set_attribute_value)
  (defun set_attribute_value (ent tag value / sub-ent ent-data)
    "Set an attribute value on a block insert by tag name."
    (setq sub-ent (entnext ent))
    (while sub-ent
      (setq ent-data (entget sub-ent))
      (if (and (= (cdr (assoc 0 ent-data)) "ATTRIB")
               (= (strcase (cdr (assoc 2 ent-data))) (strcase tag)))
        (progn
          (entmod (subst (cons 1 value) (assoc 1 ent-data) ent-data))
          (entupd sub-ent)
          (setq sub-ent nil)  ; stop
        )
        (if (= (cdr (assoc 0 ent-data)) "SEQEND")
          (setq sub-ent nil)
          (setq sub-ent (entnext sub-ent))
        )
      )
    )
  )
)

;; -----------------------------------------------------------------------
;; Startup message
;; -----------------------------------------------------------------------

(setq *mcp-ipc-protocol* 3)
(princ (strcat "\n=== MCP Dispatch v" *mcp-version* " loaded ==="))
(princ "\nIPC directory: ")
(princ *mcp-ipc-dir*)
(princ "\nReady for commands via (c:mcp-dispatch)")
(princ)
