# 🗄 Backup token = MongoDB सारखा database

एक backup token = एक database. File backup (`tgbak`) आधीसारखाच चालतो.

```
तुमचं app / mongo2tg.py  ──HTTPS + token──▶  server disk (SQLite, decrypt केलेला)
                                                  │ काही सेकंदात, encrypted (AES-256-GCM)
                                                  ▼
                                            Telegram backup group   ← कायमची copy
```

**आधी हे समजून घ्या**
* हा MongoDB server **नाही**: `MongoClient("mongodb://…")` याला जोडता येत नाही. App मध्ये `tgmongo.py` (किंवा HTTP API) वापरावं लागतं.
* नाहीत: aggregate, secondary/unique index, transactions, `$where`, GridFS API. Query साठी collection scan होतो (`_id` string/ObjectId असेल तर थेट), म्हणून लाखो documents वर हळू.

## 1. Server setup (एकदाच)

| Env | गरज | अर्थ |
|---|---|---|
| `MONGO_URI` | Koyeb/Render वर **आवश्यक** | token आणि database ची यादी (कोणते Telegram messages). हे नसेल आणि disk पुसली तर database सापडत नाही |
| `SESSION_KEY` | आधीच आवश्यक | `DB_MASTER_KEY` रिकामी असेल तर database encryption साठी वापरली जाते |
| `DB_MASTER_KEY` | सुचवलेली | वेगळी encryption key: `openssl rand -hex 32` |
| `CACHE_PERCENT` | `70` | server वरची local copy disk च्या इतक्या % पर्यंत |
| `CACHE_DAYS` | `30` | इतके दिवस न वापरलेली local copy काढली जाते |
| `DB_DIR` | `DATA_DIR/tgdb` | decrypt केलेला data कुठे ठेवायचा (disk किंवा temp disk) |
| `DB_FLUSH_SEC` | `5` | write नंतर इतका वेळ थांबून Telegram वर upload |
| `DISK_LIMIT_MB` | रिकामं | plan ची disk limit host disk पेक्षा लहान असेल तर (file cache साठी) |

⚠️ **Key एकदा सेट केली की बदलू नका आणि वेगळी जपून ठेवा.** Key हरवली/बदलली तर Telegram वरचा data उघडत नाही.
`DB_MASTER_KEY` नंतर सेट करणार असाल तर `SESSION_KEY` तोच ठेवा (जुने database त्याने उघडतात).

1. Server deploy करा (README प्रमाणे), bot ला backup group मध्ये admin करा (Post, Delete messages, Manage topics).
2. Bot → `/newtoken mydb 2048` (limit = database चा कमाल आकार MB मध्ये; बदलण्यासाठी `/setlimit`).

## 2. तुमचा MongoDB data आणणे
तुमच्या computer वर (MongoDB ला जिथून access आहे):

```bash
pip install pymongo
curl -fsSL https://YOUR_SERVER/hapi/db/script -o mongo2tg.py
export TGBAK_TOKEN=bk_tok_...            # Windows PowerShell: $env:TGBAK_TOKEN="bk_tok_..."

python3 mongo2tg.py --uri "mongodb+srv://USER:PASS@HOST" --db mydb --dry-run   # आधी फक्त मोजा
python3 mongo2tg.py --uri "mongodb+srv://USER:PASS@HOST" --db mydb             # मग पाठवा
```
इतर स्रोत:
```bash
python3 mongo2tg.py --dump dump/mydb                          # mongodump चं folder
python3 mongo2tg.py --file users.json --collection users      # mongoexport file
```
* MongoDB फक्त **वाचला** जातो. पुन्हा चालवलं तरी duplicate होत नाही (`_id` वरून); तुटलं तर तीच command परत द्या.
* `--collections a,b` — निवडक; `--drop` — server वरचं collection आधी रिकामं करा (पूर्ण replace).
* MongoDB मधून delete केलेले documents `--drop` शिवाय server वर तसेच राहतात.
* शेवटी Telegram वर पोहोचल्याची आणि count ची तपासणी होते.

## 3. App मधून वापरणे
```bash
curl -fsSL https://YOUR_SERVER/hapi/db/client -o tgmongo.py
```
```python
from tgmongo import TGDB
db = TGDB(token="bk_tok_...")                       # किंवा env TGBAK_TOKEN
db.users.insert_one({"name": "Asha", "age": 30})
db.users.find({"age": {"$gte": 18}}, sort=[("age", -1)], limit=10)
db.users.update_one({"name": "Asha"}, {"$inc": {"age": 1}}, upsert=True)
db.users.delete_many({"age": {"$lt": 18}})
db.flush()                                          # Telegram वर सुरक्षित होईपर्यंत थांबा
```
Query: `$eq $ne $gt $gte $lt $lte $in $nin $exists $regex $not $size $all $elemMatch $and $or $nor`
Update: `$set $unset $inc $push $addToSet ($each) $pull $rename $setOnInsert` किंवा पूर्ण replace.

### HTTP (कोणत्याही भाषेतून)
`POST /hapi/db/<op>` + `Authorization: Bearer <token>` + JSON (MongoDB Extended JSON). `op`: `insert find count update delete drop import collections status flush`.
```bash
curl -s "https://YOUR_SERVER/hapi/db/find?relaxed=1" -H "Authorization: Bearer $TGBAK_TOKEN" \
  -d '{"collection":"users","filter":{"age":{"$gte":18}},"limit":10}'
```
`update`/`delete` ला अनेक documents साठी `"multi": true`; write सोबत `"sync": true` दिलं तर Telegram upload साठी थांबतो (`on_telegram` पहा).

## 4. Data कधी सुरक्षित असतो
* Write आधी server disk वर जातो, साधारण `DB_FLUSH_SEC` (सतत writes असतील तर ~30 s) नंतर Telegram वर. या मधल्या काळात server **crash** झाला आणि disk पुसली तर ते शेवटचे writes जातात. महत्त्वाच्या write साठी `flush()` / `"sync": true`.
* Normal restart/redeploy (SIGTERM) वेळी बाकी writes आधी upload करण्याचा प्रयत्न होतो (~15 s).
* Restart नंतर पहिली request Telegram मधून data आणते; तोपर्यंत `503` येऊ शकतो — `tgmongo.py` आपोआप थांबून पुन्हा प्रयत्न करतो.
* एकावेळी एकच server instance ठेवा.

## 5. Cache limit (70% किंवा 30 दिवस)
ही limit फक्त **server वरच्या local copy** ला आहे: 30 दिवस न वापरलेली, किंवा disk 70% च्या वर गेली तर सर्वात जुनी copy काढली जाते
(Telegram वर न पोहोचलेला data कधीच नाही). Telegram वरचा data राहतो आणि पुढच्या request ला परत येतो. हेच file backup च्या cache ला पण लागू आहे.

## 6. सुरक्षा
* Token म्हणजे database चा password — code/git मध्ये टाकू नका. Leak झाला तर bot मध्ये **♻️ Rotate** (data तसाच राहतो).
* Telegram वर फक्त encrypted `.tgdb` files. Server disk वरची copy decrypt केलेली असते; key server कडे असल्यामुळे server चा मालक data वाचू शकतो (end-to-end encryption नाही).
* Backup group मधले / website वरचे `db_….tgdb` files **delete करू नका** — तोच तुमचा database आहे.
* Token **Revoke** केला तर त्या database चा access कायमचा जातो.
* Telegram चा account वाचावा म्हणून writes एकत्र करून upload होतात आणि FloodWait आला तर थांबतो. तरी खूप मोठा/सतत write load या साठी योग्य नाही.

## सोपा मार्ग: एकच script + pymongo सारखं client

**१. Backup** (तुमच्या PC वर):
```bash
pip install pymongo
curl -fsSL https://YOUR_SERVER/hapi/db/script -o mongo2tg.py
python mongo2tg.py        # MongoDB URL -> database निवडा (किंवा all) -> backup URL + token
```

**२. Project मध्ये बदल:**
```bash
curl -fsSL https://YOUR_SERVER/hapi/db/client -o tgmongo.py
```
```python
from tgmongo import MongoClient            # आधी: from pymongo import MongoClient
client = MongoClient(os.environ["TGDB_URI"])   # tgdb+https://bk_tok_...@YOUR_SERVER
users = client["shop"]["users"]            # बाकी code तोच
```

चालतं: CRUD, `create_index` (unique / TTL / compound / sparse / partial), `aggregate`, `bulk_write`,
transactions (`start_session`), `GridFS` / `GridFSBucket`, async (`AsyncMongoClient` / `AsyncIOMotorClient`, Python 3.9+).

```python
from tgmongo import MongoClient, AsyncIOMotorClient, GridFS, GridFSBucket
# import pymongo चे UpdateOne, InsertOne, IndexModel, DuplicateKeyError, BulkWriteError तसेच राहतात
```

आणखी: positional update (`$`, `$[]`, `array_filters`), `$min/$max/$mul/$pop/$pullAll/$bit/$currentDate`,
`$expr/$type/$mod`, `$text`, geo (`$near`, `$geoWithin`), `$lookup` pipeline, `$unionWith`, `$bucket`, `$out`,
`$merge`, `watch()`, `rename`, `drop_database`.

**मर्यादा**
* `$where` / `$function` नाहीत (server वर कोणताही code चालवता येईल).
* collation, schema validator, capped / time-series collection, users/roles, `$graphLookup`, `$setWindowFields`, map_reduce नाहीत.
* `$text` मध्ये stemming नाही. geo आणि text query सगळे documents तपासतात.
* `watch()` polling करतो; `operationType` फक्त `upsert` / `delete`; मागचे 1000 बदल ठेवतो.
* Transaction चालू असताना त्या token वरचे बाकी writes थांबतात (३०s idle / ६०s एकूण नंतर rollback).

## Bot मधून backup आणि setup

**Backup:** Bot → token card → **🍃 Backup your MongoDB** → URL पाठवा → DB निवडा (`1,3,2,4`, `2-4`, `all`).

**दुसऱ्या project मध्ये:**

1. `tgmongo.py` project मध्ये ठेवा (token card वरचं **📥 tgmongo.py** button) आणि `pip install pymongo`.
2. Env मध्ये `tgdb+https://TOKEN@YOUR_SERVER` टाका. Variable चं नाव कोणतंही चालतं (उदा. आधीचं `MONGO_URL`), फक्त value बदला.
3. Code:

```python
from tgmongo import MongoClient          # आधी: from pymongo import MongoClient
client = MongoClient(os.environ["MONGO_URL"])
db = client["mydb"]
```

किंवा imports न बदलता app च्या सुरुवातीला `import tgmongo; tgmongo.install()`. त्यानंतर `tgdb+` value tgmongo कडे आणि `mongodb://` value खऱ्या pymongo कडे जाते.

* `MongoClient()` ला URL न देता वापरलं तर `tgmongo` क्रमाने `MONGO_URI`, `MONGODB_URI`, `TGDB_URI`, `TGBAK_TOKEN` वाचतो (`MONGO_URL` नाही).
* URL च्या शेवटी `/dbname` लावू नका.
* tgstorage server च्या स्वतःच्या `MONGO_URI` मध्ये खरा MongoDB URL तसाच ठेवा.
* `get_default_database()` साठी env `TGDB_DB=mydb` द्या (नाहीतर `app`).
* Switch करण्याआधी project तपासा: `python tgmongo.py .`
