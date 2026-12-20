# CMS write API for mobiles (Phase 7 reference)

Read from source on 2026-12-14. No call was made to any CMS server.
- comparos-cms-web: `api.service.js`, `pages/mobiles/models/add.js`, `pages/mobiles/variants/add.js`, `components/Media/mediaApi.js`
- comparos-services: `api-gateway/src/admin/mobiles/mobiles.controller.ts`, `api-gateway/src/admin/images/images.controller.ts`, `api-gateway/src/admin/upload/upload.service.ts`, `admin-service/src/libs/dtos/mobile/mobile-model.dto.ts`, `admin-service/src/mobiles/{models,variants}/*.service.ts`, `.../models/schema/mobilemodels.schema.ts`

All paths below are relative to the API base URL (`API_BASE_URL`; images use the same URL and `API_TOKEN`). Every write needs `Authorization: Bearer <token>`. The gateway applies `JwtAuthGuard` and `PermissionsGuard`.

## Order of calls for one new phone

1. `POST admin/images/create-image` once per image → collect `_id`s
2. `POST admin/mobiles/create-mobileModel` → model `_id`
3. (optional) `POST admin/mobiles/create-mobileModelVariant` per RAM/storage variant

---

## 1. Image upload

`POST admin/images/create-image`. Permission: `IMAGE` / `isCreate`.

`multipart/form-data`:

| field | value |
|---|---|
| `file` | the image bytes (`FileInterceptor('file')`) |
| `fileName` | e.g. `vivo-x500-front.jpg` |
| `alternativeText` | alt text, e.g. "vivo X500 front" |
| `caption` | optional |
| `createdBy` | user id (optional) |
| `isAngle` | `"true"` = no watermark (the CMS UI calls this "without watermark") |

What the server does:
- `sharp` converts the image and makes thumbnail / small / medium copies.
- It stores them on S3 and saves an image record.

The response has `_id` (also accepted as `id` / `imageId`), `url`, `smallUrl`, `mediumUrl` and `thumbnailUrl`, either at the top level or under `data`. The CMS normalises this in `mediaUtils.normalizeUploadResponse`.

**Do not use `POST admin/images/import-image`.** It only saves a record of an image that is already hosted elsewhere, with no upload, so it would hotlink 91mobiles' image server (91-img.com) from compares.in.

Things to know:
- An empty file returns `{message: 'File not supported or empty file'}` instead of an error. Check that the response has an `_id`.
- The pipeline must download each image itself first (politely, same fetcher rules) and send the bytes.

---

## 2. Create model

`POST admin/mobiles/create-mobileModel`. Permission: `MOBILE_MODEL` / `isCreate`.
Update: `PUT admin/mobiles/update-mobileModel/{id}`, permission `MOBILE_MODEL` / `isUpdate`. Every field is optional on update (`UpdateMobileDto`).

Required by `CreateMobileModelDto`:

| field | type | note |
|---|---|---|
| `name` | string | not empty |
| `slug` | string | not empty |
| `brand` | Mongo id | CMS brand `_id`. Look it up with `get-mobilebrand`; the pipeline stores brand names, not ids |
| `angleImage` | Mongo id | main image, from step 1. **Required**, so a phone with no image can't be created |
| `otherImages` | Mongo id[] | required, but may be `[]` |
| `minPrice` | number | required. Upcoming phones have no price, so the CMS form sends `0` |
| `maxPrice` | number | required |

Optional, as the CMS form sends them:

```jsonc
{
  "specs": { "<section>": { "<key>": { "value": "7500", "unit": "mAh" } } },   // = clean_data.specs
  "launchedAt": "2026-11-26T00:00:00.000Z",
  "isUpcoming": false,          // what the public site queries (see spelling note below)
  "isUpcomming": false,         // what the schema/DTO define
  "status": "active",           // "active" | "upcoming" | "expired"
  "expiredAt": null,
  "phoneType": "", "oS": "",
  "avgRating": 0, "modelPopularity": 0,
  "isPopular": false, "isLatest": false, "editorChoice": false, "isGamingPhone": false,
  "description": "",
  "meta": { "title": "", "description": "", "seoH1": "" },
  "colors":   [ { "title": "Titanium Grey", "hexacode": "#8a8d8f", "image": "<image id>" } ],
  "exterior": [ { "title": "", "image": "<image id>" } ],
  "interior": [ { "title": "", "image": "<image id>" } ],
  "isPublished": false,         // ALWAYS false on create. Never true (owner decision)
  "createdBy": "<user id>"
}
```

### Gotchas found in the backend

1. **Always send `colors`, `exterior` and `interior`, even as `[]`.** `createMobileModels` does `allImages: commonImages._id`, and `commonImages` is only built when at least one of the three is present. Without them, the create crashes with a TypeError. The variant create has the same code.
2. **No whitelist.** `validateDTO` uses `whitelist: false`, and the schema is `strict: false`, so unknown or misspelled fields are not rejected; they are saved as they are. A typo won't fail; it silently writes a field nobody reads.
3. **Upcoming flag spelling.** The schema and DTO define `isUpcomming` (double m). The CMS form sends `isUpcoming`, and the public site (web-service) mostly queries `isUpcoming` (upcoming list, filters). To match editor-made products, send both. The pipeline's search parser (`core/cms.py`) should also read either spelling.
4. **Launch date spelling.** The DTO says `LaunchedAt` (capital L), but the schema field, the CMS form and the site all use `launchedAt`. Send `launchedAt`.
5. **SEO fields are swapped in the CMS form** (`meta.title` ← seoDescription, `meta.description` ← seoTitle). That is a CMS bug; the pipeline should send them correctly.
6. **`brand` must be the CMS brand `_id`.** A brand missing from the CMS (e.g. Trump Mobile, Jmax) can't be created through the model API. It needs `create-mobilebrand` first (permission `MOBILE_BRAND`), which is an editor decision.

### Publish rule (from config.yaml `publish:`)

- create → `isPublished: false`
- update → never send `isPublished`
- never send `true`

---

## 3. Variants (RAM/storage configurations)

`POST admin/mobiles/create-mobileModelVariant`. Permission: `MOBILE_VARIANT` / `isCreate`.
Update: `PUT admin/mobiles/update-mobileModelVariant/{id}` (`MOBILE_VARIANT` / `isUpdate`).
List per model: `GET admin/mobiles/get-mobileVariantByModel/{modelId}`.

`CreateMobileModelVariantDto`:

| field | type | note |
|---|---|---|
| `mobileModel` | Mongo id | **required**: the model `_id` from step 2 |
| `name` | string | required, e.g. "vivo X500 12GB RAM + 256GB" |
| `slug` | string | required |
| `minPrice`, `maxPrice` | number | required |
| `otherImages` | Mongo id[] | send `[]`; the service reads `.length`, so leaving it out crashes |
| `angleImage` | Mongo id | sent by the CMS form |
| `specs` | object | same `{section: {key: {value, unit}}}` shape |
| `isPublished` | boolean | `false`, same rule |
| `meta`, `description` | | optional |
| `colors`, `exterior`, `interior` | arrays | send `[]` (same crash as gotcha 1) |

The service saves the variant and then pushes its id into the model's `variants` array (`$push`), so the model must exist first.

Open question for Phase 7: our pipeline keeps one row per phone and folds storage pages together. 91mobiles lists configurations in the RAM/storage values ("12 GB / 16 GB"), so variants would have to be built from those, and their prices are often missing. Decide whether the pipeline creates variants or leaves them to editors.
