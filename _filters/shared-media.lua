-- Points images that several decks share at one copy in shared/.
--
-- Reads _data/shared-media.json (written by scripts/build.py):
--   {"user2026/backgrounds/x.jpg": "/shared/1e3f0a9b2c4d-x.jpg"}
-- keys are hub-root-relative paths of files in staged decks, values the
-- root-relative URL of the shared copy. A reference is resolved against the
-- folder of the document being rendered, `./` and `..` are normalised, and
-- if the result is a key, the reference is replaced by the value.
-- Rewritten: Image.src, and the attributes background-image,
-- data-background-image, background-video, data-background-video of Header
-- and Div. No map, or no match: the document is unchanged.

local map = nil          -- nil: not loaded; false: none; table: loaded
local doc_dir = nil      -- document's folder, relative to the project root

local ATTRS = {
  "background-image", "data-background-image",
  "background-video", "data-background-video",
}

local function read_map(project_dir)
  local path = project_dir .. "/_data/shared-media.json"
  local f = io.open(path, "r")
  if not f then return false end
  local text = f:read("*a")
  f:close()
  local ok, decoded = pcall(pandoc.json.decode, text)
  if not ok or type(decoded) ~= "table" then return false end
  local out, n = {}, 0
  for k, v in pairs(decoded) do
    if type(k) == "string" and type(v) == "string" then
      out[k] = v
      n = n + 1
    end
  end
  if n == 0 then return false end
  return out
end

local function normalise(path)
  local parts = {}
  for seg in path:gmatch("[^/]+") do
    if seg == ".." then
      if #parts == 0 then return nil end
      table.remove(parts)
    elseif seg ~= "." then
      parts[#parts + 1] = seg
    end
  end
  return table.concat(parts, "/")
end

local function unescape(s)
  return (s:gsub("%%(%x%x)", function(h) return string.char(tonumber(h, 16)) end))
end

local function relative_dir(input_file, project_dir)
  local input = input_file:gsub("\\", "/")
  local root = project_dir:gsub("\\", "/"):gsub("/+$", "")
  local rel = input
  if input:sub(1, #root + 1) == root .. "/" then
    rel = input:sub(#root + 2)
  end
  return (rel:match("^(.*)/[^/]*$")) or ""
end

local function lookup(ref)
  if type(ref) ~= "string" or ref == "" then return nil end
  if ref:match("^%a[%w+.-]*:") or ref:sub(1, 2) == "//" then return nil end  -- URLs
  ref = ref:gsub("[?#].*$", "")
  local joined
  if ref:sub(1, 1) == "/" then
    joined = ref                      -- root-relative: already hub-root-relative
  else
    joined = (doc_dir ~= "" and (doc_dir .. "/") or "") .. ref
  end
  local key = normalise(joined)
  if not key then return nil end
  return map[key] or map[unescape(key)]
end

local function rewrite_attrs(el)
  local changed = false
  for _, name in ipairs(ATTRS) do
    local v = el.attributes[name]
    if v then
      local new = lookup(v)
      if new then
        el.attributes[name] = new
        changed = true
      end
    end
  end
  return changed and el or nil
end

function Pandoc(doc)
  local project_dir = quarto.project and quarto.project.directory
  local input_file = quarto.doc and quarto.doc.input_file
  if not project_dir or not input_file then return nil end
  map = read_map(project_dir)
  if not map then return nil end
  doc_dir = relative_dir(input_file, project_dir)

  return doc:walk({
    Image = function(img)
      local new = lookup(img.src)
      if new then
        img.src = new
        return img
      end
    end,
    Header = rewrite_attrs,
    Div = rewrite_attrs,
  })
end
