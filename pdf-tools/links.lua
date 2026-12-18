-- Assemble les .md GitHub de Theia en un document pandoc prêt pour le PDF.
-- Métadonnées attendues : files (liste de chemins), pdfmode = combined | single
--  * chaque fichier est lu séparément ; ses ancres sont préfixées par son nom
--    (le 1er titre reçoit pour id le nom du fichier : installation, api…)
--  * liens entre .md -> liens internes (combined) ou vers le PDF voisin (single)
--  * autres liens relatifs (LICENSE, CONTRIBUTING.md…) -> GitHub
--  * supprime les badges distants et les liens « ← Retour au README »

local REPO = "https://github.com/Vadort/Theia/blob/main/"
local FMT = "markdown+gfm_auto_identifiers+autolink_bare_uris+pipe_tables+backtick_code_blocks"
  .. "-tex_math_dollars-raw_tex-subscript-superscript-citations-implicit_figures"
  .. "-fancy_lists-example_lists-definition_lists-yaml_metadata_block"
  .. "-blank_before_header-blank_before_blockquote"

local function slug(path)
  local b = path:match("([^/]+)%.md$")
  return b == "README" and "readme" or b
end

local function resolve(path)
  path = path:gsub("^%./", ""):gsub("^%.%./", "")
  local base = path:match("([^/]+)$") or path
  return path, base
end

function Pandoc(doc)
  local mode = doc.meta.pdfmode and pandoc.utils.stringify(doc.meta.pdfmode) or "combined"
  local files = {}
  local mf = doc.meta.files
  if type(mf) == "string" or pandoc.utils.type(mf) ~= "List" then mf = { mf } end
  for _, f in ipairs(mf) do files[#files + 1] = pandoc.utils.stringify(f) end

  local by_base = {}                 -- "api.md" -> "api"
  for _, f in ipairs(files) do by_base[f:match("([^/]+)$")] = slug(f) end

  local ids = {}                     -- tous les identifiants produits
  local docs = {}
  for _, f in ipairs(files) do
    local fh = assert(io.open(f, "r"))
    local d = pandoc.read(fh:read("a"), FMT)
    fh:close()
    local s = slug(f)
    local first = true
    d.blocks = d.blocks:walk({
      Header = function(h)
        if first then h.identifier = s; first = false
        else h.identifier = s .. "--" .. h.identifier end
        ids[h.identifier] = true
        return h
      end,
    })
    docs[#docs + 1] = { slug = s, blocks = d.blocks }
  end

  local function rewrite(el, s)
    local t = el.target
    if t:match("^%a[%w+.-]*:") then return nil end
    local path, frag = t:match("^([^#]*)#?(.*)$")
    if path == "" then                             -- ancre dans le même fichier
      local id = s .. "--" .. frag
      el.target = "#" .. (ids[id] and id or s)
      return el
    end
    local p, base = resolve(path)
    local target = by_base[base]
    if target and p:match("%.md$") then
      if mode == "single" then
        el.target = target .. ".pdf"
      else
        local id = target .. "--" .. frag
        el.target = "#" .. ((frag ~= "" and ids[id]) and id or target)
      end
    else
      el.target = REPO .. p
    end
    return el
  end

  local out = pandoc.Blocks({})
  for _, d in ipairs(docs) do
    local blocks = d.blocks:walk({
      Div = function(el) return el.content end,
      Image = function(el) if el.src:match("^https?://") then return {} end end,
    }):walk({
      Link = function(el)
        if pandoc.utils.stringify(el.content):match("^%s*$") and #el.content == 0 then return {} end
        return rewrite(el, d.slug)
      end,
      Para = function(el)
        local txt = pandoc.utils.stringify(el)
        if txt:match("^←%s*Retour") or txt:match("^%s*$") then return {} end
      end,
    })
    if mode == "combined" and d.slug == "readme" then
      blocks = blocks:walk({ Header = function(h)
        if h.identifier == "readme" then h.content = { pandoc.Str("Présentation") }; return h end
      end })
    end
    out:extend(blocks)
  end
  doc.blocks = out
  return doc
end
