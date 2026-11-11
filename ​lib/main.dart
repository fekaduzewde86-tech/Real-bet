import 'package:flutter/material.dart';
import 'package:supabase_flutter/supabase_flutter.dart';

void main() async {
  WidgetsFlutterBinding.ensureInitialized();
  
  await Supabase.initialize(
    url: 'https://YOUR_SUPABASE_URL.supabase.co',
    anonKey: 'YOUR_SUPABASE_ANON_KEY',
  );

  runApp(const RealBetApp());
}

class RealBetApp extends StatelessWidget {
  const RealBetApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'REAL BET',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: Colors.deepPurple),
        useMaterial3: true,
      ),
      home: const HomePage(),
    );
  }
}

class HomePage extends StatefulWidget {
  const HomePage({super.key});

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  final _supabase = Supabase.instance.client;
  List<dynamic> _odds = [];
  bool _isLoading = true;

  @override
  void initState() {
    super.initState();
    _fetchOddsData();
  }

  Future<void> _fetchOddsData() async {
    try {
      final data = await _supabase.from('odds').select();
      setState(() {
        _odds = data;
        _isLoading = false;
      });
    } catch (e) {
      setState(() {
        _isLoading = false;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('REAL BET - Odds Intelligence'),
        backgroundColor: Theme.of(context).colorScheme.inversePrimary,
      ),
      body: _isLoading
          ? const Center(child: CircularProgressIndicator())
          : _odds.isEmpty
              ? const Center(child: Text('No odds predictions available yet.'))
              : ListView.builder(
                  itemCount: _odds.length,
                  itemBuilder: (context, index) {
                    final item = _odds[index];
                    return Card(
                      margin: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                      child: ListTile(
                        leading: const Icon(Icons.sports_soccer, color: Colors.green),
                        title: Text(item['match'] ?? 'Upcoming Match'),
                        subtitle: Text('Prediction: ${item['prediction'] ?? 'N/A'}'),
                        trailing: Text(
                          item['odds_value'] != null ? '${item['odds_value']}x' : '',
                          style: const TextStyle(fontWeight: FontWeight.bold, fontSize: 16),
                        ),
                      ),
                    );
                  },
                ),
    );
  }
}
