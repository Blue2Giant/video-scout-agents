"""Local CLIP and perceptual hashes. Similarity only recalls a short list."""
import hashlib,json,math
import numpy as np
import faiss
from PIL import Image,ImageOps
from rapidfuzz.fuzz import ratio
from sources import WORK
from verify import flat

VERSION="583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299"
COS=np.cos(np.pi/32*np.outer(np.arange(8),np.arange(32)+.5))
MEAN=np.array([.48145466,.4578275,.40821073],dtype="float32")
STD=np.array([.26862954,.26130258,.27577711],dtype="float32")

def phash(im):
    a=np.asarray(im.convert("L").resize((32,32),Image.Resampling.LANCZOS))
    coef=COS@a@COS.T
    bits=coef.flatten()[1:]
    return int.from_bytes(np.packbits(bits>np.median(bits)).tobytes(),"big")

def ordered(a,b,dist=7):
    # One-to-one longest ordered match, tolerant of a missing/replaced thumbnail.
    prev=[0]*(len(b)+1)
    for x in a:
        cur=[0]
        for j,y in enumerate(b):
            cur.append(max(prev[j+1],cur[-1],prev[j]+int((x^y).bit_count()<=dist)))
        prev=cur
    return prev[-1]

def title_matches(a,b):
    x,y=flat(a["title"]),flat(b["title"])
    return abs(a["seconds"]-b["seconds"])<=2 and min(len(x),len(y))>=8 and ratio(x,y)>94

class VisualIndex:
    def __init__(self,mem):
        self.mem=mem
        self.runtime=None
        self.index=faiss.IndexFlatIP(512)
        self.ids=[]
        for row in mem.db.execute("""SELECT f.uid,f.vec FROM fingerprints f JOIN accepted a
                     ON a.space=f.space AND a.uid=f.uid WHERE f.space=? AND f.model=?""",(mem.space,VERSION)):
            self.add(row[0],np.frombuffer(row[1],dtype="float32"))

    def add(self,uid,vec):
        self.ids.append(uid)
        self.index.add(vec.reshape((1,512)))

    def start(self):
        if self.runtime:return
        import onnxruntime as ort
        ort.disable_telemetry_events()
        path=WORK/"clip.onnx"
        with path.open("rb") as stream:
            if hashlib.file_digest(stream,"sha256").hexdigest()!=VERSION:
                raise RuntimeError("CLIP 模型校验失败")
        opt=ort.SessionOptions()
        opt.intra_op_num_threads=2
        opt.inter_op_num_threads=1
        opt.log_severity_level=3
        self.runtime=ort.InferenceSession(str(path),opt,providers=["CPUExecutionProvider"])

    def encode(self,frames):
        self.start()
        hashes=[phash(im) for _,im in frames]
        a=np.stack([np.asarray(ImageOps.fit(im,(224,224),Image.Resampling.BICUBIC),dtype="float32") for _,im in frames])
        x=((a/255-MEAN)/STD).transpose((0,3,1,2)).copy()
        features=self.runtime.run(["image_embeds"],{"pixel_values":x})[0]
        faiss.normalize_L2(features)
        vec=features.mean(axis=0,keepdims=True)
        if not np.isfinite(vec).all() or not np.linalg.norm(vec):raise ValueError("无有效向量")
        faiss.normalize_L2(vec)
        return hashes,vec[0]

    def remember(self,row,hashes,vec,*,publish=True):
        self.mem.db.execute("INSERT OR REPLACE INTO fingerprints VALUES(?,?,?,?,?)",
                            (self.mem.space,row["uid"],VERSION,json.dumps(hashes),vec.tobytes()))
        if publish:self.add(row["uid"],vec)

    def nearest(self,row,hashes,vec):
        hits={}
        if self.ids:
            scores,ids=self.index.search(vec.reshape(1,512),min(5,len(self.ids)))
            hits={self.ids[idx]:float(score) for idx,score in zip(ids[0],scores[0]) if idx>=0}
        db,space=self.mem.db,self.mem.space
        for candidate in db.execute("SELECT * FROM accepted WHERE space=? AND seconds BETWEEN ? AND ?",
                        (space,row["seconds"]-2,row["seconds"]+2)):
            if title_matches(row,candidate):hits.setdefault(candidate["uid"],0.0)
        near=[]
        for uid,score in hits.items():
            old=dict(db.execute("""SELECT a.*,f.phashes FROM accepted a LEFT JOIN fingerprints f
                    ON f.space=a.space AND f.uid=a.uid AND f.model=? WHERE a.space=? AND a.uid=?""",
                    (VERSION,space,uid)).fetchone())
            prior=json.loads(old.pop("phashes") or "[]")
            matched=ordered(hashes,prior)
            similar=title_matches(row,old)
            duration=abs(row["seconds"]-old["seconds"])<=max(3,.03*row["seconds"])
            high=matched>=max(3,math.ceil(.66*max(len(hashes),len(prior)))) and duration
            if high or similar or matched>=2 or (duration and score>.966):
                near.append(dict(old,score=round(score,4),matched=matched,high=high,similar_title=similar))
        return sorted(near,key=lambda r:(r["high"],r["matched"],r["score"]),reverse=True)[:5]
