function handler(req, res) {
  res.redirect(req.query.next);
}
