-- slides-hub filter
--
-- 1. Registers the files that reveal.js background attributes point at
--    (background-iframe, background-video, background-image and their data-
--    forms) with quarto.doc.add_resource(), since Quarto's resource discovery
--    doesn't find them.
-- 2. Checks the main document's `hub` metadata, with warnings.
-- 3. Writes <link rel="canonical"> to the hub from hub.slug, in the main
--    document, unless the hub's own render has set hub.canonical. The hub's
--    address is hub.url, or else https://<owner>.github.io/<name>/ from
--    hub.repo (a hub served from its repository's GitHub Pages site).

local KNOWN_KEYS = {
  repo = true, url = true, slug = true, listed = true, entry = true,
  exclude = true, video = true,
}

local RESERVED = {
  "index", "about", "404", "search", "listings", "sitemap", "robots",
  "site_libs", "shared", "cname", "feed", "scripts", "tests", "requirements",
  "readme", "styles", "license",
}

local BG_ATTRS = {
  "background-iframe", "data-background-iframe",
  "background-video", "data-background-video",
  "background-image", "data-background-image",
}

local function warn(msg)
  quarto.log.warning("[slides-hub] " .. msg)
end

local function str(x)
  if x == nil then return nil end
  if type(x) == "string" then return x end
  if type(x) == "boolean" or type(x) == "number" then return nil end
  return pandoc.utils.stringify(x)
end

local function file_exists(path)
  local f = io.open(path, "rb")
  if f then f:close() return true end
  return false
end

local function dirname(path)
  return path:match("^(.*)[/\\][^/\\]*$") or "."
end

local function input_dir()
  local input = quarto.doc.input_file
  if input and input ~= "" then return dirname(input) end
  return "."
end

-- A path relative to the document, or nil for URLs and absolute paths.
local function local_path(value)
  if value == nil or value == "" then return nil end
  if value:match("^%a[%w+.-]*:") then return nil end -- http:, data:, …
  if value:match("^/") or value:match("^#") then return nil end
  local p = value:gsub("[?#].*$", "")
  if p == "" then return nil end
  return p
end

local registered = {}

local function register(attrs)
  for _, name in ipairs(BG_ATTRS) do
    local value = attrs[name]
    local p = local_path(value)
    if p and not registered[p] then
      registered[p] = true
      local decoded = p:gsub("%%(%x%x)", function(h)
        return string.char(tonumber(h, 16))
      end)
      local full = input_dir() .. "/" .. decoded
      if file_exists(full) then
        -- add_resource() resolves a relative path against the extension's
        -- own folder, so pass the absolute path of the file
        quarto.doc.add_resource(full)
      else
        warn(name .. '="' .. value .. '": file not found')
      end
    end
  end
end

-- Is this the deck (the document the hub lists)? Its output is index.html
-- at the project root, or it is a revealjs document in a project with no
-- index document at its root.
local function is_main()
  local input = quarto.doc.input_file or ""
  local projdir = quarto.project and quarto.project.directory
  local output = PANDOC_STATE and PANDOC_STATE.output_file or ""
  local out_base = output:match("([^/\\]+)$") or output
  if not projdir or projdir == "" then
    return true -- a single document: it is the deck
  end
  local in_root = dirname(input) == projdir
  if in_root and out_base == "index.html" then return true end
  if quarto.doc.is_format("revealjs") then
    for _, ext in ipairs({ "qmd", "md", "Rmd", "rmd", "ipynb" }) do
      if file_exists(projdir .. "/index." .. ext) then return false end
    end
    return true
  end
  return false
end

local function valid_slug(slug)
  if type(slug) ~= "string" then return false, "not a string" end
  if not slug:match("^[A-Za-z0-9][A-Za-z0-9-]*$") then
    return false, "must match ^[A-Za-z0-9][A-Za-z0-9-]*$"
  end
  local lower = slug:lower()
  for _, r in ipairs(RESERVED) do
    if lower == r then return false, "reserved name" end
  end
  return true, nil
end

-- The raw value of a metadata field: strings for MetaInlines/MetaString,
-- booleans as booleans.
local function raw(x)
  if x == nil then return nil end
  local t = pandoc.utils.type(x)
  if t == "boolean" then return x end
  if t == "Inlines" or t == "Blocks" or t == "string" then
    return pandoc.utils.stringify(x)
  end
  return x
end

local function check_meta(meta)
  -- A Quarto website fills in pagetitle from the file name ("index") when a
  -- document has neither pagetitle nor title: treat that as missing.
  local pagetitle = meta.pagetitle and pandoc.utils.stringify(meta.pagetitle)
  local stem = (quarto.doc.input_file or ""):match("([^/\\]+)%.[^./\\]+$")
  if pagetitle == nil or (meta.title == nil and pagetitle == stem) then
    warn("no pagetitle: the hub lists the deck under a fallback title")
  end
  if meta.date == nil then
    warn("no date: the hub lists the deck under a fallback date")
  end
  local citation = meta.citation
  local ctype = nil
  if citation ~= nil and pandoc.utils.type(citation) == "table" then
    ctype = str(citation.type)
  end
  if ctype ~= "speech" then
    warn("citation.type isn't speech" .. (ctype and (" (it is " .. ctype .. ")") or ""))
  end

  local hub = meta.hub
  if hub == nil then
    warn("no hub key (hub: repo:, slug:): the deck names no hub, and gets no canonical link")
    return nil
  end
  if pandoc.utils.type(hub) ~= "table" then
    warn("hub should be a map (repo:, slug:, listed:)")
    return nil
  end
  for k, _ in pairs(hub) do
    if not KNOWN_KEYS[k] then
      warn("unknown key hub." .. tostring(k))
    end
  end
  if hub.listed ~= nil and type(hub.listed) ~= "boolean" then
    warn("hub.listed should be true or false; treated as true")
  end
  local repo = hub.repo ~= nil and raw(hub.repo) or nil
  if repo == nil then
    warn("no hub.repo (owner/name of the hub's repository): publish can't tell the hub")
  elseif type(repo) ~= "string" or not repo:match("^[%w_.-]+/[%w_.-]+$") then
    warn("hub.repo should look like owner/name")
    repo = nil
  end
  if hub.slug == nil then
    warn("no hub.slug: the deck keeps its submodule path on the hub, and gets no canonical link")
    return nil
  end
  local slug = raw(hub.slug)
  local ok, why = valid_slug(slug)
  if not ok then
    warn("hub.slug " .. tostring(str(hub.slug) or slug) .. " is invalid (" .. why .. "): no canonical link")
    return nil
  end
  local site = hub.url ~= nil and str(hub.url) or nil
  if site == nil and repo then
    local owner, name = repo:match("^([^/]+)/(.+)$")
    if name:lower() == owner:lower() .. ".github.io" then
      site = "https://" .. name:lower() .. "/"
    else
      site = "https://" .. owner:lower() .. ".github.io/" .. name .. "/"
    end
  end
  if site == nil then
    warn("no hub.url or hub.repo: no canonical link")
    return nil
  end
  if not site:match("/$") then site = site .. "/" end
  return slug, site
end

local function has_hub_canonical(meta)
  local hub = meta.hub
  return hub ~= nil and pandoc.utils.type(hub) == "table" and hub.canonical ~= nil
end

return {
  {
    Header = function(el)
      register(el.attributes)
    end,
    Div = function(el)
      register(el.attributes)
    end,
  },
  {
    Meta = function(meta)
      if not is_main() then return nil end
      local slug, site = check_meta(meta)
      if slug and quarto.doc.is_format("html") and not has_hub_canonical(meta) then
        quarto.doc.include_text(
          "in-header",
          '<link rel="canonical" href="' .. (site .. slug .. "/"):gsub('"', "&quot;") .. '">'
        )
      end
      return nil
    end,
  },
}
