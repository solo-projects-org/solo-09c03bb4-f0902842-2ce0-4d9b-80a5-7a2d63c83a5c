#!/usr/bin/env bash
# 向运行中的平台载入两种卷型（A/B）的样例对照表与考点报送。
# 用法：samples/load_samples.sh [BASE_URL]   默认 http://localhost:5000
set -euo pipefail
BASE="${1:-http://localhost:5000}"
cd "$(dirname "$0")"

echo "== 上传对照表 =="
curl -sf -F paper_type=A -F file=@mapping_A.csv "$BASE/api/mappings"; echo
curl -sf -F paper_type=B -F file=@mapping_B.csv "$BASE/api/mappings"; echo

echo "== 考点报送 =="
curl -sf -F site=site01 -F paper_type=A -F file=@report_site01_A.csv "$BASE/api/reports"; echo
curl -sf -F site=site01 -F paper_type=B -F file=@report_site01_B.csv "$BASE/api/reports"; echo
curl -sf -F site=site02 -F paper_type=B -F file=@report_site02_B.csv "$BASE/api/reports"; echo

echo "完成。打开 $BASE/ 查看最新汇总，$BASE/versions 查看/下载各版本。"
