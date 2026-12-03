# Character sheets and empty backgrounds

Read `prompts/masterclass-workflow.md`, `prompts/original/style_reference.md`, and `prompts/original/4- CHARACTER IMAGE PROMPTS.txt` / `5- IMAGE PROMPTS.txt` first. All `reference_prompt` and `empty_prompt` descriptions MUST be written strictly in **ENGLISH** (zero Devanagari).

1. **Wave 1 — Characters (`CHAR-01-...`, tagged `@CHAR-01-...` in Flow):**
   For each visible human, entity/ghost, or isolated body part produce ID (`CHAR-XX-NAME`), display name, `reference_kind` (`human`, `creature`, `body-part`, or `object`), and reusable English `reference_prompt`:
   - Age, natural adult build, skin tone, jawline/eyes/nose/brows, hair colour/length/style, facial hair, distinguishing marks (bindi, glasses, scar, jewellery, tilak), exact Indian clothing (with explicit pockets/accessories if characters pull items from them later — never reference an unapproved jacket or pocket in a scene).
   - Full-body neutral three-quarter standing pose on a **solid plain neutral grey studio background** with even lighting.
   - **NEVER** include beds, charpais, courtyards, rain, rooms, night darkness, furniture, or scene actions inside `reference_prompt`.
   - For supernatural entities/chudails/ghosts include: `pale or greenish-grey skin, long messy black hair, glowing white or red eyes, tattered saree, eerie under-glow` (and specify `silver ghungroo anklets` if feet/bells appear later).
   - For signature recurring vehicles/props (bicycle, scooter, lantern, ring, diary) specify exact structure cleanly (`two-wheeled black iron bicycle`) or add a dedicated `reference_kind: "object"` sheet so Flow never invents extra wheels or changes shape.
   - Never rely on disembodied/headless framing with a full-body `CHAR-*` sheet; if an insert shows only an isolated hand or grounded foot, create a dedicated `reference_kind: "body-part"` sheet or frame the lower legs grounded naturally on earth/floor.
   - Repeat explicit 2D style exclusions: `2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, Indian character design, flat 2D vector art, no 3D, no CGI, no photorealism, no text, no watermark, --ar 16:9`.

2. **Wave 2 — Empty Background Plates (`BG-01-...`, tagged `#BGD-01-...` in Flow):**
   For every distinct room or camera angle (`BG-01-VERANDA-WIDE`, `BG-02-VERANDA-CLOSE`, etc.) produce ID (`BG-XX-NAME`), display name, and reusable English `empty_prompt`:
   - Completely EMPTY location: **no people, no characters, no ghosts, no silhouettes, no disembodied hands**.
   - Lock floor/wall materials, door/window states, fixed furniture, props, and moody teal-blue rainy night lighting with amber practical lamp light.
   - Create **2–3 angle variations** for recurring primary rooms so multi-scene stories cut cleanly between wide, medium, and detail plates.

3. **Order of execution:** `studio.py flow` generates every Character first (naming it `@CHAR-*`), every Background second (naming it `#BGD-*`), and then composes each Scene opening by attaching `#BGD-*` FIRST followed by each visible `@CHAR-*` one-by-one as Flow `Ingredient` chips.
