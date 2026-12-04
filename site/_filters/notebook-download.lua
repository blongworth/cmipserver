-- Notebook pages (site/notebooks/*.ipynb): add a link to download the source
-- notebook at the top of the page. The .ipynb is copied to the output by
-- `resources` in _quarto.yml. data-noresolveinput stops Quarto from rewriting
-- the link to the rendered .html page.
return {
  {
    Pandoc = function(doc)
      local input = quarto.doc.input_file or ""
      if not quarto.doc.is_format("html") or not input:match("%.ipynb$") then
        return doc
      end
      local name = pandoc.path.filename(input)
      local link = pandoc.Link(
        { pandoc.RawInline("html", '<i class="bi bi-download" aria-hidden="true"></i> '),
          pandoc.Str("Download this notebook (.ipynb)") },
        name, "",
        pandoc.Attr("", {}, { { "download", name }, { "data-noresolveinput", "true" } })
      )
      doc.blocks:insert(1, pandoc.Div(pandoc.Para({ link }), pandoc.Attr("", { "notebook-download" })))
      return doc
    end
  }
}
