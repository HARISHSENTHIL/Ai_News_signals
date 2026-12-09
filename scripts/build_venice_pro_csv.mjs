import fs from "node:fs/promises";
import path from "node:path";

const [appCatalogPath, apiCatalogPath, outputDir] = process.argv.slice(2);
if (!appCatalogPath || !apiCatalogPath || !outputDir) {
  throw new Error("Usage: node build_venice_pro_csv.mjs <app-catalog.json> <api-catalog.json> <output-dir>");
}

const [appCatalog, apiCatalog] = await Promise.all([
  fs.readFile(appCatalogPath, "utf8").then(JSON.parse),
  fs.readFile(apiCatalogPath, "utf8").then(JSON.parse),
]);

const apiById = new Map(apiCatalog.data.map((model) => [model.id, model]));
const sourceDate = "2026-10-27";
const appSource = "Authenticated Venice app endpoint: /api/app/models";
const apiSource = "https://api.venice.ai/api/v1/models?type=all";
const pricingSource = "https://docs.venice.ai/overview/pricing";

function csvCell(value) {
  if (value === null || value === undefined) return "";
  const text = String(value);
  return /[",\n\r]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}

function toCsv(headers, rows) {
  return [headers, ...rows]
    .map((row) => row.map(csvCell).join(","))
    .join("\n") + "\n";
}

function collectUsd(node, currentPath = [], values = []) {
  if (node === null || node === undefined) return values;
  if (typeof node !== "object") return values;
  for (const [key, value] of Object.entries(node)) {
    const nextPath = [...currentPath, key];
    if (key === "usd" && typeof value === "number" && !nextPath.includes("upscale")) {
      values.push(value);
    } else {
      collectUsd(value, nextPath, values);
    }
  }
  return values;
}

function rawCreditFlag(model) {
  return Object.hasOwn(model, "usesCredits") ? String(model.usesCredits) : "omitted";
}

function statusFor(model) {
  return model.usesCredits === true ? "Paid - consumes credits" : "Included - no credits per prompt/generation";
}

function variantFor(model) {
  return model.family?.variant ?? "";
}

function privacyFor(model, apiModel) {
  if (apiModel?.model_spec?.privacy) return apiModel.model_spec.privacy;
  if (model.capabilities?.private === true) return "private";
  if (model.capabilities?.private === false) return "anonymized/provider";
  return "";
}

function pricingDetails(model, apiModel) {
  const appPricing = model.pricing ?? null;
  const apiPricing = apiModel?.model_spec?.pricing ?? null;
  const appInput = appPricing?.inputPricePerMToken ?? "";
  const appOutput = appPricing?.outputPricePerMToken ?? "";
  const appCached = appPricing?.cachedInputPricePerMToken ?? "";
  const apiInput = apiPricing?.input?.usd ?? "";
  const apiOutput = apiPricing?.output?.usd ?? "";
  const apiCached = apiPricing?.cache_input?.usd ?? "";
  const mediaValues = model.type === "image" || model.type === "video" ? collectUsd(apiPricing) : [];
  const minMedia = mediaValues.length ? Math.min(...mediaValues) : "";
  const maxMedia = mediaValues.length ? Math.max(...mediaValues) : "";
  return {
    appInput,
    appOutput,
    appCached,
    apiInput,
    apiOutput,
    apiCached,
    minMedia,
    maxMedia,
    appRaw: appPricing ? JSON.stringify(appPricing) : "",
    apiRaw: apiPricing ? JSON.stringify(apiPricing) : "",
  };
}

function readableVariant(value) {
  return {
    textToVideo: "Text to Video",
    imageToVideo: "Image to Video",
    referenceToVideo: "Reference to Video",
    videoToVideo: "Video to Video",
  }[value] ?? value;
}

const selectedTypes = ["text", "image", "video"];
const rows = [];
const readableRows = [];

for (const type of selectedTypes) {
  for (const model of appCatalog[type].models) {
    const apiModelId = model.apiModelId ?? model.id;
    const apiModel = apiById.get(apiModelId) ?? apiById.get(model.id);
    const pricing = pricingDetails(model, apiModel);
    const notes = [];
    if (!Object.hasOwn(model, "usesCredits")) {
      notes.push("usesCredits omitted; Venice app treats the optional flag as false");
    }
    if (type === "video" && !apiModel?.model_spec?.pricing) {
      notes.push("Video price varies by settings; request a Venice quote before generation");
    }
    if (!apiModel) notes.push("No matching record in live public API catalog");

    rows.push([
      type,
      model.friendly_name,
      model.id,
      apiModelId,
      variantFor(model),
      model.active === true,
      model.proOnly === true,
      rawCreditFlag(model),
      statusFor(model),
      model.usesCredits === true ? "Credits deducted" : type === "image" ? "Counts toward Pro image allowance" : "Covered by Pro subscription",
      model.maxContextLength ?? apiModel?.model_spec?.availableContextTokens ?? "",
      privacyFor(model, apiModel),
      pricing.appInput,
      pricing.appOutput,
      pricing.appCached,
      pricing.apiInput,
      pricing.apiOutput,
      pricing.apiCached,
      pricing.minMedia,
      pricing.maxMedia,
      pricing.appRaw,
      pricing.apiRaw,
      notes.join("; "),
      appSource,
      apiSource,
      pricingSource,
      sourceDate,
    ]);

    const included = model.usesCredits !== true;
    const readableNotes = [];
    if (included) readableNotes.push("Included status applies inside the Venice app; API calls remain paid");
    if (!Object.hasOwn(model, "usesCredits")) readableNotes.push("Credit flag omitted; app treats it as not credit-billed");
    if (type === "video") readableNotes.push("Price depends on generation settings; request a quote in Venice");
    readableRows.push([
      type[0].toUpperCase() + type.slice(1),
      model.friendly_name,
      model.id,
      apiModelId,
      readableVariant(variantFor(model)),
      included ? "Included in Pro App" : "Credits Required",
      included ? (type === "image" ? "No extra credits; counts toward Pro image allowance" : "No extra credits; covered by Pro subscription") : "Credits are deducted",
      model.proOnly === true ? "Yes" : "No",
      model.maxContextLength ?? apiModel?.model_spec?.availableContextTokens ?? "",
      privacyFor(model, apiModel),
      "Always paid separately",
      pricing.apiInput,
      pricing.apiOutput,
      pricing.apiCached,
      pricing.minMedia,
      pricing.maxMedia,
      readableNotes.join("; "),
      sourceDate,
    ]);
  }
}

rows.sort((a, b) => {
  const typeOrder = selectedTypes.indexOf(a[0]) - selectedTypes.indexOf(b[0]);
  if (typeOrder !== 0) return typeOrder;
  const accessOrder = a[8].localeCompare(b[8]);
  return accessOrder !== 0 ? accessOrder : a[1].localeCompare(b[1]);
});

readableRows.sort((a, b) => {
  const typeOrder = selectedTypes.indexOf(a[0].toLowerCase()) - selectedTypes.indexOf(b[0].toLowerCase());
  if (typeOrder !== 0) return typeOrder;
  const accessOrder = (a[5] === "Included in Pro App" ? 0 : 1) - (b[5] === "Included in Pro App" ? 0 : 1);
  return accessOrder !== 0 ? accessOrder : a[1].localeCompare(b[1]);
});

const technicalHeaders = [
  "model_type",
  "model_name",
  "app_model_id",
  "api_model_id",
  "variant",
  "active",
  "pro_only",
  "uses_credits_raw",
  "pro_plan_access",
  "app_cost_behavior",
  "context_tokens",
  "privacy",
  "app_metadata_input_usd_per_1m_tokens",
  "app_metadata_output_usd_per_1m_tokens",
  "app_metadata_cached_input_usd_per_1m_tokens",
  "public_api_input_usd_per_1m_tokens",
  "public_api_output_usd_per_1m_tokens",
  "public_api_cached_input_usd_per_1m_tokens",
  "api_media_min_usd_excluding_upscale",
  "api_media_max_usd_excluding_upscale",
  "app_pricing_json",
  "api_pricing_json",
  "notes",
  "app_classification_source",
  "api_catalog_source",
  "pricing_documentation",
  "captured_date",
];

const readableHeaders = [
  "Model Type",
  "Model Name",
  "Venice App Model ID",
  "API Model ID",
  "Variant",
  "Pro App Access",
  "Cost Inside Pro App",
  "Requires Pro Subscription",
  "Context Window (Tokens)",
  "Privacy",
  "API Billing",
  "API Input Price (USD per 1M Tokens)",
  "API Output Price (USD per 1M Tokens)",
  "API Cached Input Price (USD per 1M Tokens)",
  "Image API Minimum Price (USD)",
  "Image API Maximum Price (USD)",
  "Important Notes",
  "Data Captured Date",
];

const summaryRows = [];
for (const type of selectedTypes) {
  const models = appCatalog[type].models;
  const included = models.filter((model) => model.usesCredits !== true).length;
  const paid = models.filter((model) => model.usesCredits === true).length;
  const explicitFree = models.filter((model) => model.usesCredits === false).length;
  const omitted = models.filter((model) => !Object.hasOwn(model, "usesCredits")).length;
  summaryRows.push([type, models.length, included, paid, explicitFree, omitted, sourceDate]);
}
summaryRows.push([
  "all_three",
  summaryRows.reduce((sum, row) => sum + row[1], 0),
  summaryRows.reduce((sum, row) => sum + row[2], 0),
  summaryRows.reduce((sum, row) => sum + row[3], 0),
  summaryRows.reduce((sum, row) => sum + row[4], 0),
  summaryRows.reduce((sum, row) => sum + row[5], 0),
  sourceDate,
]);

await fs.mkdir(outputDir, { recursive: true });
await fs.writeFile(path.join(outputDir, "venice_pro_model_access_technical.csv"), toCsv(technicalHeaders, rows), "utf8");
await fs.writeFile(path.join(outputDir, "venice_pro_model_access.csv"), toCsv(readableHeaders, readableRows), "utf8");
await fs.writeFile(
  path.join(outputDir, "venice_pro_models_included.csv"),
  toCsv(readableHeaders, readableRows.filter((row) => row[5] === "Included in Pro App")),
  "utf8",
);
await fs.writeFile(
  path.join(outputDir, "venice_pro_models_credits_required.csv"),
  toCsv(readableHeaders, readableRows.filter((row) => row[5] === "Credits Required")),
  "utf8",
);
await fs.writeFile(
  path.join(outputDir, "venice_pro_model_summary.csv"),
  toCsv(
    ["model_type", "total_models", "included_for_pro", "paid_with_credits", "explicit_uses_credits_false", "flag_omitted_treated_as_included", "captured_date"],
    summaryRows,
  ),
  "utf8",
);

console.log(JSON.stringify({ detailRows: rows.length, summaryRows }, null, 2));
