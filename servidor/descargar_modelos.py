import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import models  # noqa: E402

models.ensure(os.environ.get("COLLOQUIA_MODEL", "large-v3-turbo"), lambda text, p: None, cpp=False, literal=True)
print("Modelos descargados en", models.MODELS_DIR)
