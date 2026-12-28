# دليل التشغيل للإنتاج

خطوات عملية لنشر الباك اند بشكل آمن وقابل للصيانة.

## 1) المتطلبات

- سيرفر Linux (2 vCPU / 4GB RAM كحد أدنى مريح)
- Docker + Docker Compose
- دومين يشير لـ IP السيرفر (A record)
- منافذ 80 و 443 مفتوحة

## 2) إعداد الأسرار

```bash
cd /opt/ai-backend   # أو مسار المشروع
cp .env.production.example .env.production
chmod 600 .env.production
```

املأ على الأقل:

| المتغير | ملاحظة |
|---------|--------|
| `ENVIRONMENT=production` | يعطّل DEBUG ويفعّل HSTS |
| `DEBUG=false` | |
| `POSTGRES_PASSWORD` | قوية وعشوائية |
| `JWT_SECRET_KEY` | `openssl rand -hex 32` |
| `AI_API_KEY` | مفتاح المزود الحقيقي |
| `AI_PROVIDER` | openai / anthropic / gemini / deepseek |
| `FRONTEND_URL` | https://your-domain.com |
| `CORS_ORIGINS` | `["https://your-domain.com"]` |
| `PAYMENT_PROVIDER` | stripe أو paypal |
| `STRIPE_*` أو `PAYPAL_*` | من لوحة المزود |
| `SMTP_*` | لإيميلات حقيقية (تحقق/إعادة تعيين) |

## 3) التشغيل

```bash
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml ps
curl -sS https://your-api-domain.example/health
```

المتوقع من `/health`:

```json
{"status":"ok","database":"ok"}
```

## 4) HTTPS عبر Certbot (ملخص)

1. ضع دومينك في `nginx/nginx.conf` (القسم المعطّل لـ 443).
2. تأكد أن `location /.well-known/acme-challenge/` يعمل على المنفذ 80.
3. احصل على الشهادة:

```bash
docker compose run --rm certbot certonly --webroot -w /var/www/certbot \
  -d your-domain.com --email you@example.com --agree-tos --no-eff-email
```

4. ألغِ تعليق كتلة SSL في `nginx.conf` وأعد تشغيل nginx:

```bash
docker compose restart nginx
```

## 5) Webhooks الدفع

- **Stripe:** أضف endpoint  
  `https://api.your-domain.com/billing/webhook/stripe`  
  واحفظ `STRIPE_WEBHOOK_SECRET`.
- **PayPal:** سجّل webhook للأحداث `BILLING.SUBSCRIPTION.*`  
  واحفظ `PAYPAL_WEBHOOK_ID`.

## 6) النسخ الاحتياطي

`docker-compose` يشغّل خدمة `backup` يوميًا (مجلد `./backups`).

الاستعادة لازم تصير **داخل حاوية `db`** (فيها `psql` وتقرأ `$DATABASE_URL` من `.env.production`). الاسترجاع يستبدل بيانات قاعدة البيانات الحالية بالكامل، لذلك يتطلب تأكيدًا صريحًا:

```bash
docker compose -f docker-compose.prod.yml exec -e CONFIRM_RESTORE=YES -T db \\
  sh /scripts/restore.sh /backups/backup_XXXXXXXX_XXXXXX.sql.gz
```

## 7) المراقبة السريعة

| فحص | أمر |
|-----|-----|
| صحة التطبيق | `curl /health` |
| المقاييس | `curl /metrics` |
| السجلات | `docker compose logs -f app nginx` |

## 8) Smoke test بعد كل نشر

```bash
./scripts/smoke.sh https://api.your-domain.com
```

يفحص `/health` و `/billing/plans`.

## 9) قائمة تحقق قبل إطلاق عام

- [ ] `DEBUG=false` و `ENVIRONMENT=production`
- [ ] CORS مضبوط على دومين الفرونت فقط
- [ ] JWT وكلمات مرور DB قوية
- [ ] SMTP يعمل (رسالة تجريبية)
- [ ] Stripe/PayPal webhook مضبوط
- [ ] HTTPS صالح
- [ ] نسخة احتياطية واستعادة مجرّبة مرة واحدة
- [ ] النسخ الاحتياطية محفوظة خارج نفس القرص/الخادم ومراقَب نجاحها
- [ ] Privacy + Terms منشورتان على الفرونت


## 10) Object Storage للملفات

التطبيق يدعم S3-compatible Object Storage مع fallback محلي أثناء مرحلة الانتقال.

اضبط هذه المتغيرات **كلها** عند تفعيل التخزين الخارجي:

- `S3_BUCKET`
- `S3_ENDPOINT_URL`
- `S3_REGION`
- `S3_ACCESS_KEY_ID`
- `S3_SECRET_ACCESS_KEY`
- `S3_CREDENTIAL_VERSION_REF` — تسمية إصدار غير سرية تديرها أنت (مثل `b2-app-key-2026-12`). غيّرها عند تدوير المفاتيح؛ لا تضع المفتاح أو السر نفسه في هذا المتغير.

غياب `S3_CREDENTIAL_VERSION_REF` يمنع عمليات S3 الجديدة من الكتابة. كل تدوير ينتج Storage Profile جديداً؛ لا تُنسب الملفات القديمة تلقائياً إلى الإصدار الجديد، وتظل عمليات القراءة/التنظيف ذات المصدر غير المعروف موقوفة حتى التسوية. لا تُجرِ Migration أو تدويراً إنتاجياً قبل خطة ترحيل موثقة.

يستخدم العميل AWS Signature Version 4 ويتحقق من الوصول إلى الـ bucket عبر `head_bucket`.

### Backblaze B2

B2 يوفر S3-Compatible API. شكل Endpoint هو:

`https://s3.<region>.backblazeb2.com`

مثال:

`S3_ENDPOINT_URL=https://s3.us-west-004.backblazeb2.com`

استخدم Application Key مخصصًا للـ S3 API، وليس Master Application Key.

> التفعيل الفعلي يحتاج إنشاء Bucket وحساب/مفاتيح المزود وإدخال الأسرار في Render/GitHub. لا تُحفظ المفاتيح في Git.
