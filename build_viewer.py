import json
t = open("viewer_template.html").read()
t = t.replace("/*__ROUTING__*/", open("routing.js").read()).replace("/*__MODEL__*/", json.dumps(json.load(open("model.json"))))
open("mall_navigator.html", "w").write(t); print(len(t)//1024, "KB")
