# API versioning & deprecation

- All routes under `/api/v1`. No `/v2` yet.
- Admin legacy raw + `items`/`total` AND newer `{success,message,data,meta}` envelope unioned keys; NOT abruptly replacing. `/me`, `/admin/payouts`, `/admin/customers`, `/admin/receipts` raw + extras.
- Deprecation: announce field removal; keep legacy keys N releases; `Deprecation`/`Sunset` headers before removal. New endpoints use envelope. `/admin/reports/{id}/export` not added.
- Stable error `{success:false,message,error{code,message}}`; `UNAUTHENTICATED/FORBIDDEN`; 422; 409; 429; 500 no-leak.
