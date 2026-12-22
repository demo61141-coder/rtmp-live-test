# RTMP লাইভ টেস্ট (Streamlit + ffmpeg)

শুধু দুটো box:
1. Google Drive ভিডিওর লিংক paste করে **Load**।
2. YouTube থেকে কপি করা Stream URL আর stream key একই box-এ paste করে
   **Start Live**। শুধু key paste করলেও চলবে।

একবারে সর্বোচ্চ ১৫ মিনিট, লুপ নেই। Stream key সেভ হয় না, লগে
redact করে দেখানো হয়।

## নিরাপত্তা
- অ্যাপটা Streamlit-এ **Private** করে Deploy করুন — শুধু মালিকের
  অ্যাকাউন্টে খুলবে, আলাদা পাসওয়ার্ড লাগবে না।
- চাইলে পরে Secrets-এ নিজের `APP_PASSWORD` বসিয়ে বাড়তি পাসওয়ার্ডও
  চালু করা যায়। পাসওয়ার্ড কারো কাছে পাঠাবেন না।
- টেস্টের সময় YouTube লাইভ Unlisted/Private রাখুন।

## Streamlit Cloud-এ Deploy
1. share.streamlit.io → New app → এই repo, branch `main`, main file `app.py`।
2. Advanced settings-এ app visibility **Private** করুন (Secrets খালি
   রাখলেও চলবে)।
3. Deploy।

## সীমা
Streamlit Cloud ফ্রি সার্ভার লম্বা লাইভের জন্য নির্ভরযোগ্য নয়।
স্থায়ী ব্যবহারের জন্য নিজের VPS-এ একই অ্যাপ বসান।
