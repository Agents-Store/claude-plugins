#!/usr/bin/env node

/**
 * PDF Reader
 * Extracts text content from PDF files using pdf-parse.
 *
 * Uses the pdf-parse 2.x API (`new PDFParse({ data })`, `getText()`, `getInfo()`,
 * `destroy()`), which reads PDFs written by both engines (Playwright and pdfkit).
 * pdf-parse 2.x needs Node 20.16+ (not 21) or 22.3+ (the plugin as a whole: 20.19+ or 22.12+).
 *
 * Usage: node read_pdf.js <input.json>
 * Input: JSON file with { inputPath: "path/to/file.pdf" }
 * Output: JSON to stdout { success, text, pages, info }
 */

const fs = require("fs");
const path = require("path");

async function main() {
  try {
    const inputPath = process.argv[2];
    if (!inputPath) throw new Error("Usage: node read_pdf.js <input.json>");

    const raw = fs.readFileSync(inputPath, "utf-8");
    const input = JSON.parse(raw);

    if (!input.inputPath) throw new Error("inputPath is required");
    if (!fs.existsSync(input.inputPath)) throw new Error(`File not found: ${input.inputPath}`);

    const { PDFParse } = require("pdf-parse");
    const parser = new PDFParse({ data: new Uint8Array(fs.readFileSync(input.inputPath)) });
    let textResult;
    let infoResult;
    try {
      // An empty pageJoiner keeps the text free of the "-- N of M --" page markers.
      textResult = await parser.getText({ pageJoiner: "" });
      infoResult = await parser.getInfo();
    } finally {
      await parser.destroy();
    }
    const info = infoResult.info || {};

    console.log(
      JSON.stringify({
        success: true,
        text: textResult.text,
        pages: textResult.total,
        info: {
          title: info.Title || null,
          author: info.Author || null,
          subject: info.Subject || null,
          creator: info.Creator || null,
          producer: info.Producer || null,
          creationDate: info.CreationDate || null,
        },
      })
    );
  } catch (err) {
    console.log(JSON.stringify({ success: false, error: err.message }));
    process.exit(1);
  }
}

main();
