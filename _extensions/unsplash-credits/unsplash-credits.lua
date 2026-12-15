-- unsplash-credits: fill a `::: {.unsplash-credits}` placeholder with the
-- credits for the Unsplash photos used in the document.
--
-- Photos are found in the document (Image sources and background-image /
-- data-background-image attributes) by their file's base name,
-- `<name>-<id>-unsplash.<jpg|jpeg|webp>`. Credits are read from
-- `unsplash.yml` (see README.md). This filter never uses the network and never
-- fails the render.

local MAX_WIDTH = 60 -- as the R chunk: name plus description fit in 60 characters
local DEFAULT_FILE = "unsplash.yml"

local function warn(msg)
  msg = "[unsplash-credits] " .. msg
  if quarto and quarto.log and quarto.log.warning then
    quarto.log.warning(msg)
  else
    io.stderr:write("WARNING: " .. msg .. "\n")
  end
end

local function ulen(s) return utf8.len(s) or #s end

-- first n characters of a UTF-8 string
local function usub(s, n)
  local last = utf8.offset(s, n + 1)
  if last then return s:sub(1, last - 1) end
  return s
end

-- Photo references ---------------------------------------------------------

local function url_decode(s)
  return (s:gsub("%%(%x%x)", function(h) return string.char(tonumber(h, 16)) end))
end

-- Returns name-part, id for a path or URL, or nil.
local function parse_photo(path)
  if type(path) ~= "string" then return nil end
  path = path:gsub("[?#].*$", "")
  local dir, base = path:match("^(.*)/([^/]*)$")
  if not base then dir, base = "", path end
  base = url_decode(base)
  -- the hub renames files to /shared/<hash12>-<name>
  if dir:match("shared$") then
    local rest = base:match("^%x%x%x%x%x%x%x%x%x%x%x%x%-(.+)$")
    if rest then base = rest end
  end
  local stem = base:match("^(.+)%-unsplash%.[jJ][pP][eE]?[gG]$")
    or base:match("^(.+)%-unsplash%.[wW][eE][bB][pP]$")
  if not stem then return nil end
  -- the id is the last 11 characters of the stem (it may contain - or _),
  -- and is separated from the name by one hyphen
  if ulen(stem) < 13 then return nil end
  local n = ulen(stem)
  local id = stem:sub(utf8.offset(stem, n - 10))
  local rest = stem:sub(1, utf8.offset(stem, n - 10) - 1)
  if not id:match("^[%w_%-]+$") or #id ~= 11 then return nil end
  if rest:sub(-1) ~= "-" then return nil end
  return rest:sub(1, -2), id
end

local function name_from_slug(slug)
  local words = {}
  for w in slug:gmatch("[^%-]+") do
    words[#words + 1] = w:sub(1, 1):upper() .. w:sub(2)
  end
  return table.concat(words, " ")
end

-- Minimal YAML reader --------------------------------------------------------
-- Reads the restricted format of unsplash.yml: top-level keys (photo ids),
-- each with one level of `field: value` lines. Values may be plain, 'single'
-- or "double" quoted. No network, no dependencies.

local function unquote(v)
  v = v:match("^%s*(.-)%s*$")
  local q = v:sub(1, 1)
  if q == '"' then
    local body = v:match('^"(.*)"%s*$') or v:sub(2)
    body = body:gsub("\\(u(%x%x%x%x))", function(_, h) return utf8.char(tonumber(h, 16)) end)
    body = body:gsub("\\(.)", function(c)
      local map = { n = " ", t = " ", ['"'] = '"', ["\\"] = "\\", ["/"] = "/" }
      return map[c] or c
    end)
    return body
  elseif q == "'" then
    local body = v:match("^'(.*)'%s*$") or v:sub(2)
    return (body:gsub("''", "'"))
  end
  return (v:gsub("%s+#.*$", ""))
end

local function parse_credits(text)
  local credits, current = {}, nil
  for line in (text .. "\n"):gmatch("(.-)\r?\n") do
    if not line:match("^%s*$") and not line:match("^%s*#") then
      local indent, rest = line:match("^(%s*)(.*)$")
      if #indent == 0 then
        local k = rest:match('^"(.-)"%s*:%s*$') or rest:match("^'(.-)'%s*:%s*$")
          or rest:match("^([^%s:][^:]*):%s*$") or rest:match("^([^%s:][^:]*):%s+#.*$")
        if k then
          current = {}
          credits[k] = current
        else
          current = nil
        end
      elseif current then
        local f, v = rest:match("^([%w_%-]+):%s*(.*)$")
        if f then current[f] = unquote(v) end
      end
    end
  end
  return credits
end

local function read_file(path)
  local fh = io.open(path, "r")
  if not fh then return nil end
  local s = fh:read("a")
  fh:close()
  return s
end

local function dirname(p)
  return p:match("^(.*)/[^/]*$") or "."
end

local function is_absolute(p) return p:sub(1, 1) == "/" or p:match("^%a:[/\\]") ~= nil end

local function candidate_dirs()
  local dirs = {}
  if quarto and quarto.project and quarto.project.directory then
    dirs[#dirs + 1] = quarto.project.directory
  end
  if quarto and quarto.doc and quarto.doc.input_file then
    dirs[#dirs + 1] = dirname(quarto.doc.input_file)
  end
  dirs[#dirs + 1] = "."
  return dirs
end

local function load_credits(meta)
  local file = DEFAULT_FILE
  local cfg = meta["unsplash-credits"]
  if cfg then
    if pandoc.utils.type(cfg) == "Inlines" or pandoc.utils.type(cfg) == "string" then
      file = pandoc.utils.stringify(cfg)
    elseif cfg.file then
      file = pandoc.utils.stringify(cfg.file)
    end
  end
  local tried = {}
  if is_absolute(file) then
    tried[1] = file
  else
    for _, d in ipairs(candidate_dirs()) do tried[#tried + 1] = d .. "/" .. file end
  end
  for _, p in ipairs(tried) do
    local text = read_file(p)
    if text then return parse_credits(text), p end
  end
  return nil, file
end

-- Collecting photos, in document order -----------------------------------------

local function collect(doc)
  local photos, seen = {}, {}
  local function add(path)
    local slug, id = parse_photo(path)
    if id and not seen[id] then
      seen[id] = true
      photos[#photos + 1] = { id = id, slug = slug }
    end
  end
  local function attrs(el)
    local a = el.attributes
    add(a["background-image"]); add(a["data-background-image"])
  end
  doc:walk({
    traverse = "topdown",
    Image = function(img) add(img.src); attrs(img) end,
    Div = attrs, Header = attrs, Span = attrs, Link = function(l) attrs(l) end,
  })
  return photos
end

-- Building the list ----------------------------------------------------------------

local function words(s)
  local out = {}
  local first = true
  for w in s:gmatch("%S+") do
    if not first then out[#out + 1] = pandoc.Space() end
    out[#out + 1] = pandoc.Str(w)
    first = false
  end
  return out
end

local function credit_item(photo, entry)
  local name = (entry and entry.name ~= "" and entry.name) or name_from_slug(photo.slug)
  local desc = (entry and entry.description and entry.description ~= "" and entry.description) or "Photo"
  local limit = math.max(1, MAX_WIDTH - ulen(name))
  local text = usub(desc, limit)
  if ulen(desc) > limit then text = text .. "…" end
  local url = "https://unsplash.com/photos/" .. photo.id
  local inlines = words(name .. ":")
  inlines[#inlines + 1] = pandoc.Space()
  inlines[#inlines + 1] = pandoc.Link(words(text), url)
  return { pandoc.Plain(inlines) }
end

function Pandoc(doc)
  local ok, result = pcall(function()
    local has_placeholder = false
    doc:walk({ Div = function(d)
      if d.classes:includes("unsplash-credits") then has_placeholder = true end
    end })
    if not has_placeholder then return nil end

    local photos = collect(doc)
    local credits, where = load_credits(doc.meta)
    if not credits then
      warn("no credits file found (looked for '" .. tostring(where) ..
        "'); using names from file names. Run unsplash-fetch.ts to create it.")
      credits = {}
    end

    local items = {}
    for _, photo in ipairs(photos) do
      local entry = credits[photo.id]
      if not entry then
        warn("photo " .. photo.id .. " (" .. name_from_slug(photo.slug) ..
          ") is not in " .. DEFAULT_FILE .. "; using the file name. Run unsplash-fetch.ts.")
      end
      items[#items + 1] = credit_item(photo, entry)
    end

    return doc:walk({ Div = function(d)
      if d.classes:includes("unsplash-credits") then
        d.content = #items > 0 and { pandoc.BulletList(items) } or {}
        return d
      end
    end })
  end)
  if not ok then
    warn("failed to build credits (" .. tostring(result) .. "); leaving the document unchanged")
    return nil
  end
  return result
end
