-- Minimal test version of the hub's shared-media filter: rewrites Image
-- sources listed in _data/shared-media.json.
local map = nil

local function load()
  if map ~= nil then return map end
  map = {}
  local dir = quarto.project.directory
  if not dir then return map end
  local f = io.open(pandoc.path.join({dir, "_data", "shared-media.json"}), "r")
  if not f then return map end
  map = quarto.json.decode(f:read("a")) or {}
  f:close()
  return map
end

local function key(src)
  if src:match("^%a[%w+.-]*:") or src:sub(1, 1) == "/" then return nil end
  local dir = quarto.project.directory
  local input = quarto.doc.input_file
  local rel = pandoc.path.make_relative(pandoc.path.directory(input), dir)
  return pandoc.path.normalize(pandoc.path.join({rel, src})):gsub("^%./", "")
end

function Image(img)
  local k = key(img.src)
  local m = load()
  if k and m[k] then
    img.src = m[k]
    return img
  end
end
