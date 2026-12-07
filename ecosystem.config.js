module.exports = {
  apps: [{
    name: "futu_scanner",
    script: "main.py --once",
    interpreter: "./.venv/bin/python",
    autorestart: true,
    watch: false
  }]
}