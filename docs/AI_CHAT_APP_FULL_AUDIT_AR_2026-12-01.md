# التقرير الشامل لمراجعة AI Chat App
## مراجعة معمارية وتقنية وأمنية وصلاحيات وفهرسة RAG

- **المستودع:** [HVA09/ai-chat-app](https://github.com/HVA09/ai-chat-app)
- **تاريخ المراجعة:** 1 ديسمبر 2026
- **الفرع الذي تمت مراجعته:** `main`
- **Commit أساس المراجعة:** `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`
- **لغة التقرير:** العربية
- **نوع المراجعة:** قراءة مصدر وإعدادات وملفات توثيق ونتائج CI على GitHub
- **نطاق التغيير:** هذا المستند فقط؛ لم تُعدّل شيفرة التطبيق أو قاعدة البيانات أو إعدادات النشر.

> **تنبيه منهجي:** هذا تدقيق ساكن للمصدر وإعدادات المستودع. لم يُنفذ اختبار اختراق على خدمة منشورة، ولم تُفحص أسرار Render أو قاعدة الإنتاج أو S3 الحقيقية، ولم يُشغّل المشروع محلياً. لذلك يميز التقرير بين الخلل الذي يظهر مباشرة في الشيفرة، والمخاطر المشروطة بإعداد الإنتاج، والمناطق التي تحتاج اختباراً ديناميكياً.

---

# 1. الملخص التنفيذي

المشروع ليس نموذجاً أولياً بسيطاً؛ بل منصة واسعة تعتمد على FastAPI وReact وPostgreSQL وpgvector وRedis وCelery، وتضم محادثات، وملفات، ومشاريع، ومساحات عمل، وRAG، وAgent، وMCP، وWebhooks، وبناء معاينات للمشاريع.

التقسيم العام للتطبيق معقول، كما توجد ضوابط جيدة في المصادقة، ورفع الملفات، وSSRF، ومعالجة بعض حالات التخزين والحذف. لكن المراجعة كشفت عن فجوات تكامل مهمة بين هذه الوحدات. الخطر الأكبر ليس اختيار تقنية خاطئة، بل عدم اتساق فرض الصلاحيات وحالة الملفات بين كل مسارات الوصول.

## 1.1 أهم النتائج

| الأولوية المقترحة | النتيجة | طبيعة الدليل |
|---|---|---|
| **P1** | بعض مسارات الملفات تعتمد على عضوية Workspace ولا تتحقق من Project ACL | خلل ظاهر في الشيفرة |
| **P1** | بعض المسارات تتجاوز RBAC المخصص وتستخدم الدور الأساسي مباشرة | خلل ظاهر في الشيفرة |
| **P1** | إزالة عضو Workspace لا تزيل بالضرورة ProjectMember القديمة | خلل في دورة حياة الصلاحيات |
| **P1** | Chat fallback لا يستبعد بوضوح الملفات ذات `deletion_pending` | خلل ظاهر في استعلامات السياق |
| **P1 مشروط** | إعداد Embeddings الافتراضي في Render غير متسق بين المزود والنموذج | تعارض ظاهر في Blueprint، وقد توجد Overrides غير ظاهرة |
| **P1 مشروط** | التخزين المحلي الاحتياطي لا يضمن بقاء الملفات على Render Free | اعتماد على إعداد S3 الفعلي |
| **P2** | بصمات Embeddings مخزنة، لكن الاسترجاع لا يفرض توافق البصمة الحالية | فجوة سلامة RAG |
| **P2** | استخراج النص وتوليد Embeddings يحدثان ضمن مسار رفع HTTP | خطر أداء وقابلية توسع |
| **P2** | Redis غير دائم ويستخدم LRU، بينما تعتمد عليه جلسات وطوابير | خطر اعتمادية وتشغيل |
| **P2** | تنفيذ Python محدود لغوياً لكنه ليس عزلاً مستقلاً على مستوى النظام | مخاطرة عزل أدوات Agent |
| **P2** | عمال الاسترداد الدوري لبعض Outbox اختياريون وغير ظاهر تفعيلهم في Blueprint | فجوة تشغيلية |
| **P2** | قيود الميزانية قد لا تعمل إذا كانت أسعار النماذج غير مهيأة | خطر ضبط تكلفة |
| **P3** | README الخاص بالـBackend يحتوي تعليمات قديمة تخالف التنفيذ الحالي | مشكلة توثيق وصيانة |

## 1.2 الحكم العام

**لا أوصي بالتوسع في الميزات قبل معالجة الصلاحيات وسلامة RAG والتخزين.** يمكن اعتبار بنية المشروع أساساً قابلاً للتطوير، لكنها تحتاج إغلاق فجوات الوصول إلى البيانات، وإكمال دورة رفع وفهرسة الملفات، والتحقق من إعدادات الإنتاج قبل اعتمادها للتعامل مع بيانات خاصة أو حساسة.

---

# 2. نطاق المراجعة وحدودها

تمت مراجعة جوانب من المستودع تشمل:

- بنية Backend وFrontend والخدمات المساندة.
- Routers وServices وModels وSchemas.
- المصادقة والجلسات و2FA.
- Workspace RBAC وProject ACL.
- Files API ودورة رفع الملفات وتنزيلها وحذفها.
- File extraction وEmbeddings وpgvector وRAG.
- Chat fallback وسياق المحادثة.
- Agent Jobs وأدوات التنفيذ.
- MCP وSSRF transport.
- Webhooks وتوقيع الرسائل وإعادة المحاولة.
- Preview Builder ومعاينات المشاريع.
- Storage وRedis وCelery وRender.
- README ووثائق استقرار المشروع ونتائج CI وPull Requests المفتوحة.

لم يتم التحقق من:

- قيم Secrets الفعلية في Render.
- حالة قاعدة PostgreSQL المنشورة أو سجلاتها.
- وجود S3 bucket فعلياً وصحة صلاحياته وسياسة الاحتفاظ فيه.
- إعدادات DNS وTLS الفعلية للدومين.
- نتائج اختبار اختراق حي أو استغلال عملي.
- الأداء تحت حمل حقيقي أو عدد متزامن من المستخدمين.
- جودة الاسترجاع على مجموعة مستندات إنتاجية حقيقية.

---

# 3. خريطة المشروع والهيكل المعماري

## 3.1 المكونات الرئيسية

| المجلد/الملف | المسؤولية |
|---|---|
| `ai-backend/` | خدمة API والمنطق الخلفي |
| `ai-backend/app/routers/` | مسارات HTTP والصلاحيات |
| `ai-backend/app/services/` | منطق AI وRAG والملفات والتخزين والأدوات |
| `ai-backend/app/models/` | نماذج SQLAlchemy |
| `ai-backend/app/schemas/` | عقود وعمليات التحقق Pydantic |
| `ai-backend/app/auth/` | المصادقة والجلسات و2FA |
| `ai-backend/migrations/versions/` | تغييرات مخطط قاعدة البيانات عبر Alembic |
| `ai-backend/tests/` | اختبارات Backend |
| `ai-frontend/` | واجهة React |
| `ai-frontend/src/components/` | مكونات الواجهة |
| `ai-frontend/src/hooks/` | Hooks ومنطق تفاعل الواجهة |
| `ai-frontend/src/lib/` | API clients ومساعدات مشتركة |
| `preview-builder/` | خدمة منفصلة لبناء معاينات مشاريع JavaScript |
| `sdk/` | حزم وأدوات تكامل |
| `docs/` | توثيق معماري وأمني وسجلات قرارات |
| `render.yaml` | Blueprint لخدمات Render |
| `.github/workflows/` | CI وCodeQL وفحوص البناء |

## 3.2 ملاحظة معمارية

التقسيم بين الطبقات جيد من حيث المبدأ، لكن المورد الواحد له طرق دخول متعددة. فالملف، مثلاً، يمكن الوصول إليه من Files API أو Project APIs أو Chat RAG أو Chat fallback أو Assistant Knowledge أو Agent Tools أو Image Indexing.

لا يكفي أن تكون صلاحية الوصول صحيحة في خدمة RAG إذا كان REST endpoint آخر يستطيع تنزيل الملف دون تطبيق نفس Project ACL. المطلوب هو سياسة وصول مركزية ومشتركة لكل العمليات، وليس دوالاً متقاربة تختلف بين Router وآخر.

## 3.3 مشكلة كثرة المسؤوليات

بعض الملفات كبيرة ومتعددة المسؤوليات، مثل:

- `ai-backend/app/routers/chat.py`
- `ai-backend/app/routers/files.py`
- `ai-backend/app/tasks.py`
- `ai-backend/app/services/tools/registry.py`

هذه الملفات تجمع عدة مراحل تشغيلية وأمنية. هذا لا يثبت خطأً وظيفياً بمفرده، لكنه يجعل مراجعة كل مسار وصول أصعب ويرفع احتمال اختلاف التحقق بين مسارات متشابهة.

**التوصية:** تفكيك تدريجي بعد تثبيت السلوك والاختبارات، مع إبقاء منطق Authorization وFile Lifecycle وRAG في خدمات مستقلة قابلة للاختبار.

---

# 4. التقنيات المستخدمة

| الطبقة | التقنية المرصودة | التقييم |
|---|---|---|
| Backend language | Python | مناسب |
| API framework | FastAPI | مناسب |
| ORM | SQLAlchemy | مناسب |
| Data validation | Pydantic | مناسب |
| Database | PostgreSQL | مناسب |
| Vector retrieval | pgvector | مناسب |
| Schema migrations | Alembic | مناسب |
| Cache/queue backend | Redis أو خدمة متوافقة | مناسب، لكن خطة التشغيل ضعيفة للديمومة |
| Background jobs | Celery | مناسب |
| Frontend | React 19 | مناسب |
| Build tool | Vite 8 | مناسب |
| Styling | Tailwind CSS | مناسب |
| Internationalization | i18next | مناسب |
| AI providers | OpenAI وAnthropic وGemini ومزودون متوافقون | تعدد مفيد |
| Agent integration | MCP SDK وأدوات داخلية | مناسب مع ضرورة استمرار الحماية |
| Preview isolation | bubblewrap في خدمة منفصلة | اتجاه جيد |

## 4.1 عدم اتساق I/O المتزامن وغير المتزامن

بعض المسارات معرفة بـ `async def`، لكنها تستخدم SQLAlchemy `Session` متزامنة واستدعاءات I/O متزامنة. كما أن رفع الملفات قد ينفذ استخراج النص وتوليد Embeddings داخل الطلب نفسه، وخدمة Embeddings تحتوي استدعاءات HTTP متزامنة.

هذا ليس دليلاً على فساد البيانات، ولكنه قد يحجز Event Loop أو موارد الخادم أثناء انتظار قاعدة البيانات أو المزود الخارجي.

**الأثر المحتمل:** تراجع throughput وزيادة latency تحت تزامن مرتفع، خصوصاً في رفع الملفات أو فهرستها.

**التوصية:** اعتماد نمط متسق للعمليات غير المتزامنة، أو نقل العمليات الثقيلة إلى Worker، وعدم تنفيذ OCR/Extraction/Embeddings ضمن زمن طلب الرفع.

## 4.2 قفل إصدارات الاعتماديات

توجد نطاقات مرنة في Python requirements وFrontend package specifications، ولم يظهر Lockfile قياسي واضح ضمن الشجرة التي تمت مراجعتها.

قد يؤدي ذلك إلى تثبيت نسخ مختلفة بين عمليتي بناء في تاريخين مختلفين.

**التوصية:**
- إضافة Lockfile مناسب لمدير الحزم المستخدم.
- قفل بيئة Python بطريقة قابلة لإعادة الإنتاج.
- استخدام `npm ci` أو `yarn --immutable` عندما يتوفر Lockfile مناسب.
- إجراء تحديثات الاعتماديات بشكل مقصود عبر PR منفصل وCI.

## 4.3 TypeScript

الواجهة تستخدم React/JSX وليس TypeScript في الأجزاء التي راجعتها. هذا ليس عيباً أمنياً مباشراً، لكنه يضعف اكتشاف أخطاء أنواع البيانات وتعاقدات API وقت التطوير في قاعدة شيفرة كبيرة.

**التوصية:** اعتماد TypeScript تدريجياً، وليس إعادة كتابة الواجهة كاملة دفعة واحدة.

---

# 5. مراجعة الصلاحيات والتحكم بالوصول

هذه المنطقة هي أعلى المخاطر في التدقيق.

التصميم يحتوي على مستويين رئيسيين:

1. Workspace membership وWorkspace RBAC.
2. Project membership وProject ACL.

عضوية Workspace وحدها لا تعني تلقائياً أن العضو يحق له قراءة كل Project داخلها.

## 5.1 P1 — تجاوز Project ACL في ملفات Workspace Projects

الملف:
[ai-backend/app/routers/files.py](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/routers/files.py)

المواضع الرئيسية:
- `_get_accessible_project()`
- `_get_accessible_file()`
- `list_files()`
- `upload_file()`
- `download_file()`
- `attach_file_to_conversation()`
- `index_image_for_rag()`

### السلوك الذي ظهر

`_get_accessible_project()` يتحقق من وجود المشروع وعضوية Workspace، لكنه لا يستدعي `can_read_project()`.

`_get_accessible_file()` يتحقق من ملكية الملف الشخصي أو عضوية Workspace، لكنه لا يفرض Project ACL عند كون الملف تابعاً لمشروع.

في المقابل، مسارات أخرى في `projects.py` و`project_files.py` تستخدم `can_read_project()` أو `can_edit_project()`.

### الأثر

عضو Workspace غير المضاف إلى Project قد يستطيع استخدام بعض مسارات Files API للوصول إلى ملفات المشروع، بحسب العملية والمسار. قد يشمل ذلك عرض الملفات أو تنزيلها أو رفع ملف إلى مشروع أو ربط ملف بمحادثة أو بدء فهرسة صورة.

هذا خلل في التحقق من حدود المشروع، ولا يتطلب اختراق حساب مستخدم آخر إذا كان المهاجم عضواً عادياً داخل Workspace نفسها.

### لماذا الاختبارات الحالية غير كافية؟

اختبارات الملفات التي تقارن مستخدمين من مساحات عمل مختلفة لا تختبر الحالة الحاسمة: مستخدم داخل Workspace نفسها لكنه غير عضو في Project.

### المعالجة المطلوبة

- فرض Project ACL على جميع عمليات الملفات المتعلقة بـ Project.
- تطبيق `can_read_project` على القراءة والتنزيل.
- تطبيق `can_edit_project` على الرفع والتعديل والربط والفهرسة التي تعد تغييراً في بيانات المشروع.
- إعادة التحقق بعد الانتظار الخارجي وقبل حفظ أي نتيجة.
- إضافة اختبارات من نفس Workspace مع ProjectMember غائب.

## 5.2 P1 — فهرسة الصور دون فحص تحرير مكافئ لإعادة فهرسة النص

المسار:
[files.py — index-image](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/routers/files.py)

إعادة فهرسة النص تستدعي `_require_file_reindex_permission()`. أما مسار فهرسة الصورة فيستخدم `_get_accessible_file()` ويتحقق من حالة الملف ونوعه، لكنه لا يفرض تحقق Project ACL / صلاحية التحرير نفسها.

كما أن استدعاء Vision خارجي قد يستغرق وقتاً؛ لذلك يلزم إعادة التحقق من المستخدم والمشروع والملف قبل اعتماد الوصف أو المتجهات.

## 5.3 P1 — بعض المسارات تتجاوز Workspace RBAC المخصص

النظام يحتوي على أدوار Workspace مخصصة وصلاحيات مثل:

- `members.manage`
- `members.invite`
- `projects.manage`
- `files.manage`
- صلاحيات إعدادات Workspace واستخدامها وسجلات التدقيق.

لكن بعض المسارات تقارن `membership.role` مباشرة مع `owner/admin` بدلاً من استخدام `has_workspace_permission()`.

أمثلة من الملفات:

| الملف | عمليات تحتاج توحيد سياسة التحقق |
|---|---|
| `workspaces.py` | Rename وModel وLimit وBudget |
| `workspaces.py` | Usage وCSV Export |
| `workspaces.py` | Audit Logs |
| `folders.py` | تعديل أو حذف مجلد مشترك |
| `workspace_conversation_comments.py` | تعديل وحذف تعليق مستخدم آخر |
| `files.py` | تحديد صلاحيات بعض عمليات ملفات Workspace |

إذا كان عضو يحمل دوراً أساسياً `admin` وتم تعيين RBAC role مخصص يقيّد صلاحياته، فالمسار الذي يفحص `membership.role` مباشرة قد يتجاهل ذلك التقييد.

**التوصية:** كل قرار صلاحية يجب أن يصدر عن سياسة مركزية، مع تعريف واضح لعلاقة الدور الأساسي بالدور المخصص، وتطبيق السياسة نفسها في كل Router.

## 5.4 P1 — ProjectMember قد تبقى بعد إزالة عضو Workspace

الملفات:
- `workspace_members.py`
- `models/project_member.py`
- `models/workspace.py`

مسار إزالة عضو Workspace يحذف سجل `WorkspaceMember`. سجل `ProjectMember` مستقل ويرتبط بالمستخدم والمشروع، ولا يرتبط بسجل عضوية Workspace.

مسار قبول الدعوة ينشئ عضوية Workspace جديدة، ولا يظهر فيه تنظيف أو إعادة ضبط شامل لعضويات المشروع السابقة.

**الأثر المحتمل:** قد تحتفظ قاعدة البيانات بسجل ProjectMember قديم، ثم تُستخدم الصلاحية القديمة بعد عودة المستخدم إلى Workspace.

**المعالجة:** ربط Project membership بدورة حياة Workspace membership أو تطبيق تنظيف/إعادة تفعيل صريح، مع اختبار إزالة عضو وإعادة دعوته.

## 5.5 صلاحيات قراءة ملفات Workspace

مسارات ملفات Workspace تعتمد في بعض الحالات على مجرد عضوية Workspace. لا تظهر في كتالوج RBAC الحالي سياسة قراءة ملفات مستقلة ومتكاملة تغطي جميع الملفات.

قد يكون هذا مقصوداً للملفات المشتركة على مستوى Workspace، لكنه لا يناسب كل بيئة مؤسسية.

ينبغي حسم سياسة المنتج: هل كل عضو يستطيع قراءة كل ملفات Workspace غير المرتبطة بمشروع؟ أم توجد ملفات خاصة وملفات مشتركة ومجلدات ذات ACL منفصل؟

## 5.6 صلاحيات Agent Jobs

هناك حراسة جيدة نسبياً في `agent_jobs.py` و`tasks.py`:

- المستخدم مالك المهمة.
- التحقق من عضوية Workspace.
- إعادة التحقق من العضوية قبل حفظ نتيجة Agent.
- إسقاط نتائج التنفيذ عند إلغاء الوصول.

لكن إنشاء Agent Job يتحقق من Workspace membership، ولا يظهر في المقطع الذي راجعته تطبيق Project ACL عند سياق المهمة. إذا تطور Agent ليعمل مباشرة على مشروع، يجب أن يكون نطاق المهمة مرتبطاً بمشروع واضح، وتفحص صلاحيات ذلك المشروع قبل كل أداة مؤثرة.

---

# 6. مراجعة الفهرسة الكاملة وRAG

## 6.1 خط سير الفهرسة الحالي

1. استقبال الملف في `routers/files.py`.
2. فحص نوع المحتوى وحجمه.
3. تخزين الملف محلياً أو في Object Storage.
4. استخراج النص عبر `file_text_extractor.py`.
5. تقسيم النص في `rag.py`.
6. توليد Embeddings عبر `embeddings.py`.
7. حفظ المقاطع والمتجهات في PostgreSQL/pgvector.
8. استرجاع أقرب المقاطع دلالياً.
9. بناء سياق Chat وإرفاق بيانات المصادر.

هذه مراحل مفهومة، لكن الفهرسة الحالية ليست شاملة لكل مصادر بيانات النظام. فـ `ProjectFile` منفصل عن `FileAttachment/FileChunk`، ولا ينبغي اعتبار كل ملفات شجرة المشروع جزءاً تلقائياً من pgvector.

## 6.2 P1 مشروط — تعارض إعدادات Embeddings في Render

في `render.yaml` الذي راجعته ظهرت القيم التالية:

| المتغير | القيمة في Blueprint |
|---|---|
| `AI_PROVIDER` | `openai` |
| `AI_MODEL` | `gpt-4o-mini` |
| `EMBEDDING_MODEL` | `gemini-embedding-001` |
| `EMBEDDING_PROVIDER` | غير محدد |
| `EMBEDDING_API_KEY` | غير محدد |

في `embeddings.py`، إذا لم يحدد `EMBEDDING_PROVIDER`، يستخدم النظام `AI_PROVIDER`. وبالتالي ينتج إعداد افتراضي يمزج OpenAI كمزود مع اسم نموذج Gemini، ويتم رفض هذا التعارض.

**الأثر:** قد ينجح رفع الملف واستخراج النص، بينما تفشل الفهرسة الدلالية. مسار الرفع يسمح بحفظ المرفق عند فشل Embeddings، ولذلك نجاح رفع الملف لا يثبت نجاح RAG.

**قيد التحقق:** قد توجد متغيرات بيئة أو Overrides يدوية في Render لا تظهر في المستودع. لذلك هذه نتيجة إعداد Blueprint، وليست إثباتاً قطعياً لإعداد الخدمة الحية.

## 6.3 P2 — بصمات فهرسة محفوظة لكنها غير مستخدمة كشرط للاسترجاع

أضاف المشروع حقولاً مفيدة إلى `FileAttachment`:

- `extracted_text_sha256`
- `indexed_text_sha256`
- `indexed_embedding_fingerprint`
- `indexed_embedding_provider`
- `indexed_embedding_model`
- `indexed_at`

لكن استعلام الاسترجاع في `rag.py` يتحقق من وجود المتجه ومن حالة الملف، ثم يرتب النتائج حسب مسافة cosine. لا يفرض توافق بصمة مزود ونموذج Embeddings المستخدمين في الفهرسة مع الإعداد النشط للاستعلام.

**مثال:** عند فهرسة الملفات بـ Gemini ثم تغيير الاستعلام إلى OpenAI، قد تُقارن متجهات من فضاءين مختلفين رغم تساوي عدد الأبعاد.

تساوي البعد 768 لا يثبت توافق الفضاء الدلالي.

**المعالجة:**
- تعريف هوية Embedding index صريحة.
- فرض التطابق بين هوية الاستعلام وهوية فهرس الملف.
- وضع سياسة للفهرس القديم: إعادة فهرسة أو استبعاد معلّم.
- عدم السماح بتبديل مزود الإنتاج دون خطة migration/reindex.
- توفير حالة تقدم وإحصاء للفهرسة القديمة.

## 6.4 حدود استخراج النص

الملف: `file_text_extractor.py`

الحد الافتراضي للاستخراج هو 20,000 حرف.

| النوع | المعالجة |
|---|---|
| TXT | قراءة نص بحد أقصى |
| CSV | قراءة صفوف بحد أقصى |
| PDF | استخراج النص من الصفحات |
| DOCX | الفقرات والجداول |
| XLSX | الأوراق والصفوف |
| الصور | وصف بصري عبر Vision في مسار منفصل |

ملاحظات:

1. المستندات الطويلة قد تُختصر قبل الفهرسة.
2. PDF المصور/الممسوح ضوئياً لا يحصل على OCR عام في مسار `pypdf` الحالي.
3. لا يظهر استخراج PowerPoint ضمن الأنواع المدعومة في هذا الملف.
4. وصف الصورة لا يعادل استخراجاً بصرياً شاملاً أو OCR موثوقاً لكل محتواها.

## 6.5 تقسيم المقاطع

الإعدادات الحالية المرصودة:

| الإعداد | القيمة |
|---|---:|
| Chunk size | 1400 حرف |
| Chunk overlap | 200 حرف |
| TOP_K الافتراضي | 6 |
| الحد الأعلى للاسترجاع | 12 |
| حد سياق RAG | 18,000 حرف |

التقسيم الحالي ثابت نسبياً ولا يراعي دائماً بنية المستند. قد تنفصل العناوين عن النص، أو تنقسم الجداول والكود بين المقاطع.

**التحسين المقترح:** تقسيم واعٍ بنوع الملف وبنيته:
- PDF: صفحات وعناوين وفقرات.
- DOCX: عناوين وفقرات وجداول.
- XLSX: أوراق وجداول وصفوف.
- CSV: مجموعات صفوف مع أسماء الأعمدة.
- Code: وحدات/دوال/كلاسات مع الاحتفاظ بالمسارات.

## 6.6 P1 — Chat fallback لا يستبعد بوضوح الملفات المحذوفة منطقياً

الملف: `chat.py`

مسار RAG الأساسي يطبق:

`FileAttachment.deletion_status == "available"`

لكن استعلامات الملفات المرتبطة بالمحادثة والاسترجاع الاحتياطي للنص الكامل لا تطبق شرط الحالة نفسه بوضوح.

**الأثر:** الملف الذي أصبح `deletion_pending` قد يظل محتواه النصي قابلاً للدخول إلى سياق Chat عبر مسار fallback أو linked attachments، رغم أن Files API يرفض إظهاره كملف متاح.

**المعالجة:** تطبيق شرط حالة الملف المتاح في جميع استعلامات السياق، بما فيها الملفات المرتبطة والاحتياطية، وإضافة اختبار يحذف ملفاً منطقياً ثم يرسل سؤالاً في المحادثة نفسها ويثبت عدم تسريب محتواه إلى النموذج.

## 6.7 P2 — حالة الصورة المفهرسة قد تكون مضللة

`image_rag.py` يحفظ وصف الصورة في `extracted_text` ثم يحاول توليد Embeddings. إذا فشل توليد المتجهات، قد يحتفظ بوصف الصورة دون وجود FileChunk vector.

لكن `_file_response()` يمكن أن يعتبر الصورة مفهرسة إذا كان `extracted_text` غير فارغ.

**الأثر:** قد ترى الواجهة حالة توحي بأن الصورة مفهرسة بالكامل، بينما المتاح هو وصف نصي فقط دون متجهات.

**المعالجة:** فصل الحالات: uploaded / extracted / embedding_pending / indexed / index_failed / deletion_pending / deleted.

## 6.8 فهرسة الصور غير تلقائية

وصف الصور يحدث بمسار صريح `/files/{id}/index-image` بدلاً من إجراء Vision مخفي عند كل رسالة. هذا قرار جيد من ناحية التكلفة والتحكم، لكن يلزم عرض حالة دقيقة للمستخدم توضح أن الصورة لم يتم تحليلها بعد أو أن التحليل فشل.

---

# 7. إدارة الملفات والتخزين

## 7.1 نقاط قوة

وجدت ضوابط مفيدة:

- استقبال متدفق للملفات.
- فحص نوع المحتوى الفعلي.
- حد أقصى لحجم الرفع.
- فحوص على أرشيفات DOCX/XLSX.
- حصص عدد الملفات ومساحة التخزين.
- أسماء تخزين عشوائية.
- استخدام مفاتيح Object Storage غير مشتقة من اسم الملف الأصلي.
- Read leases لبعض عمليات فتح الملفات.
- Tombstone وOutbox لبعض عمليات الحذف.
- حماية لمسارات fallback من الخروج عن مجلد التخزين.

## 7.2 P1 مشروط — الاعتماد على التخزين المحلي في بيئة Render Free

في `storage.py`، إذا لم تكتمل إعدادات S3، فإن `put_file()` لا يرفع الملف إلى S3 ويعتمد على التخزين المحلي.

في `render.yaml`، توجد ملاحظة بأن نظام الملفات المحلي لخدمات Render Free مؤقت، وأن التخزين الدائم يجب أن يعتمد على S3-compatible Object Storage.

**الأثر:** إذا لم تكن متغيرات S3 الفعلية مضبوطة، قد ينجح الرفع محلياً ثم تختفي الملفات عند إعادة التشغيل أو إعادة النشر.

لا يمكن التأكد من وجود مفاتيح S3 الفعلية من المستودع العام.

**المعالجة:**
- فرض اكتمال S3 في الإنتاج.
- فحص الاتصال بالـBucket عند startup/readiness.
- منع fallback المحلي في الإنتاج عند غياب S3.
- تنفيذ smoke test يرفع ملفاً ثم يعيد قراءته بعد restart/redeploy تجريبي.
- اختبار IAM/credentials بأقل صلاحيات لازمة.

## 7.3 استخراج وفهرسة ضمن طلب الرفع

رغم وجود رفع streaming، فإن extraction وEmbedding قد يحدثان أثناء نفس دورة طلب HTTP.

**الأثر المحتمل:** استهلاك CPU وذاكرة ووقت اتصال، وتأخر بقية المستخدمين.

**المعالجة:** Durable processing pipeline بفصل واضح بين:
- upload ingress
- attachment finalize
- extraction job
- embedding job
- indexing finalize

مع retries وidempotency وحالات واضحة للمستخدم.

## 7.4 Upload cleanup intents وStorage cleanup outbox

هناك تمييز بين:
- `UploadCleanupIntent`: تنظيف ملف لم يصبح Attachment صالحاً.
- `StorageCleanupOutbox`: تنظيف ملفات وأصول تخزين بعد الحذف.

وجدت أن Upload Cleanup Intent يوثق أنه لا يوجد Worker مفعّل لمعالجته دورياً. أما Storage Cleanup Outbox فمعالجته الدورية تعتمد على متغير `STORAGE_CLEANUP_OUTBOX_ENABLED=true`، ولم يظهر تفعيله في `render.yaml`.

لذلك لا ينبغي افتراض أن كل intent فاشل سيعاد تلقائياً إلى أن يُثبت تفعيل العامل ومراقبته.

## 7.5 Redis غير دائم

إعداد Render المرصود يستخدم:
- `persistenceMode: off`
- `maxmemoryPolicy: allkeys-lru`
- خطة Free.

Redis يستخدم في أكثر من Cache، بما فيها:
- refresh token rotation
- one-time auth tokens
- rate limit counters
- Celery broker/result backend

**المخاطر التشغيلية:**
- فقد مفاتيح الجلسات أو الرموز أحادية الاستخدام بعد restart أو eviction.
- فقد/تأخر مهام في الطابور.
- إعادة تعيين مفاتيح Rate Limit قبل انتهاء نافذتها.
- تذبذب الاعتمادية إذا استُخدم Redis المجاني كاعتماد أمني وتشغيلي.

**التوصية:** فصل مخزن الجلسات/الرموز الأمنية عن Cache القابل للإزالة، واستخدام طابور دائم أو ضمانات ديمومة واسترداد ملائمة للمهام.

## 7.6 تضمين Celery داخل خدمة Backend

`render.yaml` يفعّل `EMBEDDED_CELERY=true`. هذا يقلل تكلفة النشر لكنه يربط API وWorker وBeat بدورة حياة خدمة واحدة.

**الأثر:** تعطل واحد قد يؤثر في الواجهات والمهام معاً؛ كما لا يمكن توسيع العمال مستقلاً عن API.

---

# 8. أمن تنفيذ الأدوات وAgent وMCP

## 8.1 Python code execution

الملف:
[code_execution.py](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/tools/code_execution.py)

نقاط قوة:
- AST whitelist.
- منع imports وbuiltins خطرة.
- عملية فرعية مستقلة.
- مدة تنفيذ قصيرة.
- حدود CPU/RAM/FILESIZE/NOFILE/OUTPUT.
- قتل process group عند timeout في Linux.

لكن العملية الفرعية تعمل ضمن نفس بيئة الحاوية الأمنية وليست Worker أو Container/VM منفصلة. لا يظهر في هذا المسار عزل مستقل شامل للشبكة وملفات المضيف ونظام الملفات.

**النتيجة:** هذه حماية لغوية وقيود موارد مفيدة، لكنها ليست بديلاً عن OS-level sandbox لكود غير موثوق في SaaS.

يُسمح في Blueprint بأداة `python` ضمن Agent tool allowlist، لذلك يجب رفع مستوى العزل قبل إتاحة الاستخدام العام الواسع.

## 8.2 MCP SSRF

الملفات:
- `mcp_client.py`
- `mcp_ssrf_transport.py`

نقاط جيدة:
- MCP معطّل افتراضياً في Render.
- التحقق من DNS A/AAAA.
- رفض العناوين الخاصة وغير العامة.
- رفض mixed public/private answers.
- DNS pinning إلى عنوان IP تم التحقق منه.
- التحقق من peer IP بعد الاتصال.
- تعطيل proxy الموروث وredirects.
- HTTPS إلزامي في الإنتاج.

هذه ضوابط جيدة ويجب المحافظة عليها عند إضافة أي تكامل MCP جديد.

## 8.3 Webhooks

في `webhook_service.py`:
- يوجد URL validation وSSRF protection.
- DNS pinning.
- HTTPS في production.
- منع redirects.
- HMAC signature.
- payload size cap.
- retry logic.

ملاحظة: مفتاح تشفير Webhook Secret مشتق من `JWT_SECRET_KEY`. هذا يربط تدوير مفتاح JWT بقدرة فك أسرار Webhooks المخزنة.

**التوصية:** مفتاح تشفير مستقل، مع key versioning وخطة تدوير وmigration.

كما أن استرداد Webhook deliveries دورياً يتطلب `WEBHOOK_DELIVERY_RECOVERY_ENABLED=true`، ولم يظهر تفعيله في Render Blueprint.

## 8.4 Preview Builder

خدمة منفصلة تستخدم Bubblewrap في مرحلة البناء، وتعطل شبكة عملية البناء، وتمنع بعض الملفات السرية، وتستخدم `--ignore-scripts` أثناء تثبيت Dependencies.

لكن مرحلة تثبيت الحزم نفسها تحدث قبل أمر البناء المعزول. كما يجب ألا تكون خدمة Builder مكشوفة مباشرة للعامة.

**التوصيات:**
- وضعها على شبكة داخلية.
- تحديد concurrent build limits.
- حدود CPU/RAM/PID/disk والمهلة.
- إبقاء Token في Secret Manager.
- مراجعة مرحلة dependency installation وحدود الشبكة وملفات cache.
- عدم تمرير مفاتيح الإنتاج إلى ملفات المشروع أو عملية البناء.

## 8.5 TOTP replay

المصادقة تتحقق من TOTP باستخدام نافذة زمنية قريبة، ولا يظهر حفظ آخر counter مستهلك لمنع إعادة استخدام الرمز نفسه في النافذة نفسها.

**التوصية:** تخزين آخر time-step مقبول بشكل ذري، ورفض إعادة استعماله لعمليات Login و2FA management.

---

# 9. المصادقة والجلسات وHTTP Security

## 9.1 ضوابط موجودة

- bcrypt لتجزئة كلمات المرور.
- JWT مع type وexpiry وversion.
- إلزام session JTI في Access Token.
- Session database rows مع revoked_at وexpires_at.
- Refresh-token rotation.
- Redis one-time JTI consumption.
- HttpOnly cookies.
- Secure cookies في staging/production.
- SameSite=None للبيئة المعتمدة على نطاقات خدمات Render المختلفة.
- CSRF Origin validation لطلبات تغيير الحالة المعتمدة على Cookies.
- TOTP secret encryption.
- Failed login lockout.
- Rate limiting للمصادقة عبر Redis.
- عدم كشف تفاصيل الاستثناءات غير المتوقعة للمستخدم.
- Security headers وHSTS في الإنتاج.

## 9.2 ملاحظات

1. غياب منع TOTP replay كما ذُكر أعلاه.
2. Redis غير الدائم يؤثر في الاعتمادية الأمنية للـRefresh tokens والرموز أحادية الاستخدام.
3. GeneralRateLimitMiddleware يسمح بمرور الطلبات غير المصادقة عند تعطل Redis. هذا Fail-open مقصود لتفضيل التوافر، لكنه يترك واجهات غير مصادقة دون الحماية العامة أثناء العطل.
4. يجب التأكد في بيئة التشغيل من حصر TRUSTED_PROXY_NETWORKS في عناوين Proxy الفعلية وعدم الوثوق بشبكات واسعة دون الحاجة.
5. يجب أن يكون الاختبار العملي للـCSRF وCookie behavior مرتبطاً بنطاقات الإنتاج الفعلية، وليس فقط إعدادات محلية.

---

# 10. تكلفة استخدام AI والحدود

في `render.yaml`:
- `AI_PRICING_JSON={}`
- `AI_MONTHLY_BUDGET_USD=0`

القيمة صفر تعطل الحاجز العام للميزانية.

ويحسب النظام بعض التكاليف من جداول UsageLog وأسعار مزود/نموذج معرفة مسبقاً. إذا لم تتوفر أسعار لنموذج معين، لا يمكن حساب كلفته بطريقة موثوقة، ولا ينبغي اعتبار ذلك صفراً.

**التوصيات:**
- إعداد أسعار كل Provider/Model المستخدمة فعلياً.
- إظهار حالة `pricing not configured` بدلاً من عرض إنفاق ناقص.
- وضع حد مالي حقيقي في الإنتاج.
- احتساب Vision وEmbeddings وWeb Search والتكاليف الخارجية عند الحاجة.
- إضافة تنبيهات استهلاك قبل تجاوز الميزانية.
- اختبارات متزامنة لمنع عدة طلبات من تجاوز الحد المالي في الوقت نفسه.

---

# 11. التوثيق والاتساق

ملف `ai-backend/README.md` يحتوي أقساماً قديمة تتعارض مع التنفيذ الحالي.

أمثلة:
- يشير إلى أن أول مستخدم يصبح Admin تلقائياً، بينما التسجيل الحالي ينشئ User عادي، وإعداد Admin bootstrap منفصل.
- يصف `Base.metadata.create_all` كطريقة إنشاء تلقائي، بينما التطبيق يعتمد Alembic migrations.
- يصف عدداً قديماً من migrations.
- يذكر تفاصيل قديمة عن تمرير WebSocket token في query parameter، في حين أن توثيق الجذر يصف Cookie behavior الحالي.

**التوصية:** توحيد الوثائق مع التنفيذ، وحذف خطوات التشغيل القديمة، وإضافة:
- Local development.
- Production deployment.
- Environment variables.
- migrations.
- Storage setup and verification.
- Redis durability requirements.
- Worker and Beat processes.
- RAG indexing lifecycle.
- Authorization matrix.
- backup and restore procedure.

---

# 12. CI/CD وطلبات الدمج

يجب الفصل بين الفرع الرئيسي والتغييرات قيد التطوير.

## 12.1 main

نتيجة CI التي تمت مراجعتها:
[Main CI run 46389339132](https://github.com/HVA09/ai-chat-app/actions/runs/46389339132)

ظهرت وظائف الفحوص المسجلة ناجحة على main، بما فيها Backend وFrontend وSDK وProduction Compose وPreview Builder. كما ظهرت نتائج CodeQL ناجحة ضمن التشغيلات التي تمت مراجعتها.

نجاح CI لا يثبت انعدام ثغرات الصلاحيات؛ فهو يثبت اجتياز الاختبارات الموجودة، وقد تكون الاختبارات غير شاملة لحالة عضو Workspace غير عضو Project.

## 12.2 PR #813

[PR #813](https://github.com/HVA09/ai-chat-app/pull/813) — [CI run 46607216959](https://github.com/HVA09/ai-chat-app/actions/runs/46607216959)

سجل التشغيل:
- 1098 اختباراً ناجحاً.
- 8 اختبارات فاشلة.
- تحذيران.

توزعت الإخفاقات على:
- Durable parser holds.
- Storage cleanup guards.
- Upload processing dispatcher.
- Concurrent dispatchers وlocking.
- ربط Parser Holds بالـattachment/lease/processing job.

هذه نتائج PR #813 وليست نتائج main. كما أن PR كان Draft؛ لا ينبغي دمج هذا العمل قبل إصلاح اختبارات الرأس الحالي وإثبات سلامة التزامن والترحيل على PostgreSQL.

## 12.3 PRs المرتبطة

- [PR #767](https://github.com/HVA09/ai-chat-app/pull/767)
- [PR #811](https://github.com/HVA09/ai-chat-app/pull/811)
- [PR #813](https://github.com/HVA09/ai-chat-app/pull/813)

توجد في أوصافها قيود معلنة بأن أساسات durable upload/parser/cleanup ليست جميعها موصولة بعد بدورة تشغيل مكتملة. يجب التعامل معها كمراحل تطوير مفتوحة، وليس كدليل على اكتمال المعالجة.

---

# 13. مصفوفة المخاطر النهائية

التصنيف التالي تقدير مراجعة هندسية أولي، وليس CVSS score.

| ID | الأولوية | المجال | المشكلة | أثرها المحتمل |
|---|---|---|---|---|
| SEC-01 | P1 | Project ACL | Files API لا يفرض Project ACL في كل المسارات | كشف/تعديل ملفات مشروع دون عضوية مناسبة |
| SEC-02 | P1 | Workspace RBAC | بعض المسارات تتجاوز الدور المخصص | صلاحيات إدارية أوسع من الممنوح |
| SEC-03 | P1 | Membership lifecycle | ProjectMember قد تبقى بعد إزالة WorkspaceMember | استعادة صلاحية قديمة |
| SEC-04 | P1 | Image indexing | فحص Project edit غير مكافئ لإعادة فهرسة النص | تشغيل Vision على ملف خارج صلاحية المستخدم |
| SEC-05 | P1 | Chat/RAG | Fallback لا يستبعد deletion_pending بشكل موحد | وصول سياق ملف يجري حذفه |
| OPS-01 | P1 مشروط | Render Storage | احتمال الاعتماد على local ephemeral filesystem | فقد ملفات بعد restart |
| RAG-01 | P1 مشروط | Embeddings | تعارض إعداد النموذج والمزود في Blueprint | فشل الفهرسة الدلالية |
| RAG-02 | P2 | Vector index | بصمة النموذج لا تفرض توافق retrieval | نتائج دلالية غير موثوقة |
| RAG-03 | P2 | Extraction | حد 20K وعدم OCR للمسح الضوئي | فهرسة جزئية أو فارغة |
| OPS-02 | P2 | Background Jobs | Upload extraction/embedding ضمن HTTP | بطء وازدحام |
| OPS-03 | P2 | Redis | غير دائم وLRU مع جلسات وطوابير | فقد حالة أو مهام |
| OPS-04 | P2 | Outbox | recovery workers اختيارية | تراكم أعمال غير مكتملة |
| SEC-06 | P2 | Code execution | لا يوجد OS sandbox مستقل | أثر أكبر عند كسر حدود المفسر |
| SEC-07 | P2 | Webhook secrets | مشتقة من JWT secret | تعقيد تدوير المفتاح |
| SEC-08 | P2 | TOTP | لا يوجد منع replay ظاهر | إعادة استعمال الرمز خلال النافذة |
| SEC-09 | P2 | Preview builder | dependency install قبل sandbox | سطح هجوم إضافي |
| FIN-01 | P2 | AI budgets | أسعار غير مهيأة/ميزانية صفر | عدم فرض تكلفة فعلياً |
| DOC-01 | P3 | Documentation | README قديم | إعداد وتشغيل خاطئ |
| ENG-01 | P3 | Dependencies | Locking غير واضح | Builds غير قابلة لإعادة الإنتاج |

---

# 14. خطة الإصلاح حسب الأولوية

## المرحلة الأولى: حماية البيانات

1. بناء authorization policy مركزية للملفات والمشاريع.
2. فرض Project ACL على list/download/upload/attach/delete/index/reindex.
3. فرض صلاحيات RBAC المخصصة في كل عمليات Workspace.
4. معالجة ProjectMember عند إزالة العضو وإعادة دعوته.
5. إعادة التحقق من الصلاحيات بعد أي انتظار خارجي.
6. إصلاح Chat fallback لاستبعاد الملفات غير المتاحة.
7. إضافة اختبارات negative access لكل مسار وصول.

## المرحلة الثانية: سلامة RAG

1. توحيد إعدادات Render وEmbeddings.
2. التحقق من بصمة النموذج والمزود عند الاسترجاع.
3. تحديد حالات فهرسة صريحة.
4. فصل فشل extraction عن فشل embedding.
5. دعم OCR للـPDF المصور عند الحاجة.
6. تحسين chunking بحسب نوع المستند.
7. بناء مجموعة تقييم RAG تشمل Recall@K وMRR وnDCG@K وcitation correctness.
8. إضافة full reindex workflow مع progress/retry/rollback.

## المرحلة الثالثة: التخزين والعمليات الخلفية

1. فرض S3 في الإنتاج ومنع fallback المحلي الصامت.
2. اختبار استمرارية ملفات S3 بعد إعادة تشغيل الخدمة.
3. إكمال Durable Upload Processing pipeline.
4. تفعيل واختبار outbox recovery.
5. استخدام Redis بديمومة مناسبة أو فصل الوظائف الأمنية عن cache.
6. فصل Worker وBeat عن API عند التوسع.

## المرحلة الرابعة: عزل أدوات Agent والتكلفة

1. نقل Python execution إلى Sandbox مستقل.
2. عدم نشر Preview Builder للعامة.
3. فصل Webhook encryption key عن JWT.
4. منع TOTP replay.
5. إعداد AI pricing لكل نموذج ومزود.
6. فرض حدود استخدام وتكلفة متزامنة وموثوقة.

## المرحلة الخامسة: الصيانة والوثائق

1. تحديث README.
2. إضافة Lockfiles.
3. اعتماد TypeScript تدريجياً.
4. تقليل أحجام الملفات متعددة المسؤوليات بعد تغطية اختبارات كافية.
5. توثيق مصفوفة الصلاحيات وحالات فهرسة الملفات.
6. فرض نجاح CI وCodeQL ومراجعة أمنية قبل الدمج.

---

# 15. مصفوفة اختبارات الصلاحيات الإلزامية

| الحالة | النتيجة المتوقعة |
|---|---|
| مستخدم خارج Workspace | رفض كل وصول |
| عضو Workspace فقط، وغير عضو Project | رفض ملفات Project |
| Project Viewer | يسمح بالقراءة فقط |
| Project Editor | يسمح بالتعديل وفق السياسة |
| Project Manager | صلاحيات إدارة المشروع |
| Admin بدور RBAC مخصص مقيد | احترام الصلاحيات المخصصة |
| مستخدم أزيل من Workspace | رفض الوصول فوراً |
| مستخدم أعيدت دعوته | لا تعود Project ACL قديمة دون إعادة منح |
| ملف في deletion_pending | لا يدخل Chat أو RAG context |
| صلاحية ألغيت أثناء انتظار Vision | لا تحفظ نتيجة الفهرسة |
| صلاحية ألغيت أثناء انتظار Embeddings | يعاد التحقق قبل حفظ/إرجاع النتائج |

يجب تكرار الاختبارات عبر:
- Files REST API
- Project Files API
- RAG
- Chat fallback
- Agent tools
- Assistant knowledge
- Image Indexing
- Download
- Attachment linking
- Delete
- Project archive

---

# 16. معايير قبول قبل اعتبار النظام جاهزاً للإنتاج

لا أعتبر الإصلاح مكتملاً حتى تتحقق الشروط التالية:

1. لا يستطيع عضو Workspace غير عضو Project قراءة أي ملف من هذا المشروع عبر أي endpoint أو tool أو RAG path.
2. كل عمليات التعديل تمر عبر Project edit/manager policy.
3. كل endpoint يحترم custom RBAC role.
4. إزالة العضوية تلغي الوصول الفعلي إلى المشروع والملفات والجلسات ذات الصلة.
5. الملفات المحذوفة منطقياً لا تدخل أي سياق AI.
6. إعدادات Embeddings متطابقة مع النموذج المستخدم لإنتاج المتجهات.
7. تظهر حالة فهرسة صريحة وموثوقة للمستخدم.
8. جميع الملفات الإنتاجية محفوظة في Object Storage دائم.
9. فشل Redis أو Worker لا يؤدي إلى فقد غير قابل للاسترداد للمهام أو الجلسات.
10. Python وPreview Builder يعملان بحدود عزل مستقلة مناسبة.
11. الميزانيات تعمل بأسعار صحيحة لكل المزودين.
12. اختبارات Backend وFrontend وSDK وPreview وCompose وCodeQL ناجحة على نفس SHA المراد دمجه.
13. توجد اختبارات integration على PostgreSQL الحقيقي أو خدمة اختبار مكافئة، خاصةً للـlocking والتزامن والحذف.
14. توجد خطة Backup/Restore مجربة للبيانات والملفات.

---

# 17. الخلاصة

المشروع يحتوي على قاعدة تقنية جيدة ووحدات متعددة متقدمة، لكن توجد فجوات في التكامل الأمني والتشغيلي بين الملفات والمشاريع ومساحات العمل وRAG.

أهم ما يجب إصلاحه أولاً:

1. **Project ACL وWorkspace RBAC**: منع الوصول غير المقصود إلى بيانات المشاريع.
2. **File lifecycle وChat fallback**: منع استخدام محتوى الملفات التي دخلت مرحلة الحذف.
3. **Embeddings fingerprints وRender configuration**: ضمان توافق الفهرس مع نموذج الاستعلام.
4. **S3 وRedis وCelery recovery**: ضمان بقاء الملفات والمهام والجلسات.
5. **Agent execution isolation**: رفع مستوى عزل الكود غير الموثوق.

نجاح CI على main لا يلغي هذه النتائج؛ بعض المشكلات مرتبطة بحالات وصول لم تُغطَّ بالكامل باختبارات المشروع الحالية. كما أن فشل PR #813 يخص فرع التطوير ولا ينبغي نسبته إلى main.

**القرار الهندسي المقترح:** تجميد إضافة الميزات الجديدة مؤقتاً، وإغلاق ثغرات الصلاحيات وسلامة RAG والتخزين بالترتيب، ثم إعادة إجراء مراجعة تشغيلية واختبارات أمنية قبل التوسع الإنتاجي.

---

# 18. مراجع الشيفرة والـCI

- [Repository main](https://github.com/HVA09/ai-chat-app/tree/main)
- [Files Router](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/routers/files.py)
- [Project Access](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/project_access.py)
- [Workspace RBAC](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/workspace_rbac.py)
- [Workspace Members](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/routers/workspace_members.py)
- [RAG](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/rag.py)
- [Embeddings](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/embeddings.py)
- [Image RAG](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/image_rag.py)
- [File text extractor](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/file_text_extractor.py)
- [Chat Router](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/routers/chat.py)
- [Storage](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/storage.py)
- [Python execution](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/tools/code_execution.py)
- [MCP client](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/mcp_client.py)
- [MCP SSRF transport](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/mcp_ssrf_transport.py)
- [Webhook service](https://github.com/HVA09/ai-chat-app/blob/main/ai-backend/app/services/webhook_service.py)
- [Render Blueprint](https://github.com/HVA09/ai-chat-app/blob/main/render.yaml)
- [Main CI run](https://github.com/HVA09/ai-chat-app/actions/runs/46389339132)
- [PR #813](https://github.com/HVA09/ai-chat-app/pull/813)
- [PR #813 CI run](https://github.com/HVA09/ai-chat-app/actions/runs/46607216959)

---

**نهاية التقرير — 1 ديسمبر 2026**

هذا التقرير يوثق مراجعة ساكنة للمستودع عند Commit المذكور في بدايته. أي تغيير لاحق في main أو إعدادات التشغيل يحتاج مراجعة جديدة قبل اعتماد أن النتائج ما زالت مطابقة للحالة الحالية.


---

# ملحق تصحيحي — حالة PR #813 بعد تحديث 1 ديسمبر 2026

قسم 12.2 أعلاه يسجل تشغيل CI تاريخياً على نسخة أقدم من PR #813، وليس حالة الفرع الحالية. لا يجوز استخدام الأرقام الواردة فيه لوصف HEAD الحالي.

- HEAD الذي جرى التحقق منه بعد تحديث وثائق التكامل: `46d49f90464565616dbb4cf1d5164cf44876b034`.
- على هذا HEAD بدأت تشغيلات جديدة: CI `46635014737`، CodeQL `46635014907`، وPlaywright E2E `46635014796`.
- عند إعداد هذا الملحق كان CodeQL قد نجح، وPlaywright قد نجح لاحقاً، بينما بقي CI في خطوة اختبارات backend قيد التنفيذ؛ لا يجوز وصف التشغيل الكامل بأنه ناجح قبل اكتماله.
- التشغيلات السابقة على `e0377508b5affe75ae0cc2a098394ec49cd708c1` تخص ذلك الالتزام السابق فقط.
- PR #813 ما زال Draft، ولا تزال بوابات async ingress، ودورة حياة durable hold، واحتواء شجرة العمليات، واختبارات PostgreSQL المتزامنة مفتوحة. نجاح CI وحده لا يغلق هذه المتطلبات.
- في PR #811 على HEAD `b4dfbb9f0e924e2b80accae1768696c480d3eef1` فشل backend CI في خطوة `alembic upgrade head` لأن Alembic وجد أكثر من migration head. هذه هي العلة المؤكدة لذلك الفشل. أما تفاصيل فشل Playwright وسبب حالة CodeQL workflow الفاشلة فلم تتوفر ضمن check-run/job data المسترجعة، لذلك لا ننسب لهما سبباً غير مثبت. CodeQL check-run المنفصل الظاهر على الالتزام نفسه سجّل نجاح التحليل دون تنبيهات جديدة.
- PR #808 مدمج بالفعل في `main`.

هذا الملحق لا يغيّر نتائج التدقيق الساكن على commit الأساس المذكور في مقدمة التقرير. يجب إعادة فحص كل نتيجة مرتبطة بالشيفرة على HEAD الحالي قبل تحويلها إلى حكم نهائي على الحالة الحالية.
