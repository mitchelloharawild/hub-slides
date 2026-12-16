-- Hub filter for staged decks. Runs on every page, acts only on documents
-- with `hub` metadata (written to <slug>/_metadata.yml by scripts/stage.py):
--
-- * <link rel="canonical"> from hub.canonical;
-- * `pagetitle` from title / citation.title when missing (Quarto's link
--   previews use it);
-- * Open Graph / Twitter card tags: see the check-13 note below.

local function str(x)
  if x == nil then return nil end
  local s = pandoc.utils.stringify(x)
  if s == "" then return nil end
  return s
end

local function esc(s)
  return (s:gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"):gsub('"', "&quot;"))
end

function Pandoc(doc)
  if not quarto.doc.is_format("html") then return nil end
  local meta = doc.meta
  local hub = meta.hub
  if hub == nil or hub.slug == nil then return nil end

  local changed = false

  -- pagetitle
  if str(meta.pagetitle) == nil then
    local t = str(meta.citation and meta.citation.title) or str(meta.title)
    if t then
      meta.pagetitle = pandoc.MetaString(t)
      changed = true
    end
  end

  -- canonical
  local canonical = str(hub.canonical)
  if canonical then
    quarto.doc.include_text("in-header",
      '<link rel="canonical" href="' .. esc(canonical) .. '">')
  end

  return changed and doc or nil
end
